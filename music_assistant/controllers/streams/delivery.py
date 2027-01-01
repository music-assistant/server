"""
How a queue item goes out to a player: as a file, an HLS stream or a stream, and in which codec.

What the first request for the audio of an item settles stands for the rest of the playback
session of its queue, and so do whether the source of an item counts as lossy, the codec
an item with more than two channels goes out in and whether an item is passed through.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    RepeatMode,
)
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import MULTI_CHANNEL_LAYOUTS
from music_assistant.controllers.streams.audio import overlay_active
from music_assistant.controllers.streams.constants import LOSSY_SOURCE_CODECS
from music_assistant.controllers.streams.file_stream import (
    FILE_CODECS,
    FILE_MEDIA_TYPES,
    declared_frames,
    fits_in_file,
)
from music_assistant.controllers.streams.hls_stream import HLS_CODECS
from music_assistant.controllers.streams.kept_streams import MAX_KEPT_MIXES_PER_PLAYER
from music_assistant.controllers.streams.passthrough import selected_passthrough_formats
from music_assistant.controllers.streams.source_length import (
    source_length_is_known,
    source_length_is_pending,
)
from music_assistant.helpers.audio import arriving_audio_format, pcm_container_bit_depth
from music_assistant.models.player_protocol import Delivery, PlaybackQuirk

if TYPE_CHECKING:
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.streams.controller import StreamsController
    from music_assistant.controllers.streams.passthrough import PassthroughFile
    from music_assistant.models.player_protocol import PlayerProtocol


# the codecs a queue item can be handed to a player in, as a file and as an HLS stream
_DELIVERY_CODECS: dict[Delivery, tuple[ContentType, ...]] = {
    Delivery.FILE: FILE_CODECS,
    Delivery.HLS: HLS_CODECS,
}


class ItemDelivery:
    """The choice how a queue item goes out to a player, settled once per playback session."""

    def __init__(self, streams: StreamsController) -> None:
        """
        Initialize the item delivery.

        :param streams: The streams controller that serves the items.
        """
        self.streams = streams
        self.mass = streams.mass
        # Per queue, the session and what it decided once for its items: whether the
        # source of an item counts as lossy, the codec an item with more than two channels
        # goes out in (None for the codec it is streamed in otherwise), whether an item is
        # passed through, and how an item goes out
        self._lossy_sources: dict[str, tuple[str | None, dict[str, bool]]] = {}
        self._multi_channel_codecs: dict[str, tuple[str | None, dict[str, ContentType | None]]] = {}
        self._passthrough_choices: dict[str, tuple[str | None, dict[str, bool]]] = {}
        self._delivery_choices: dict[str, tuple[str | None, dict[str, Delivery]]] = {}

    def item_delivery(
        self,
        player: PlayerProtocol,
        queue_item: QueueItem,
        output_codec: ContentType | None = None,
        requested_format: AudioFormat | None = None,
        settles: bool = True,
    ) -> Delivery:
        """
        Return how the single item stream of a queue item is handed to a player.

        A file and an HLS stream (`Delivery.HLS`) have a declared length and answer requests
        for a part of them, so the player can pause, resume and seek by itself. The item goes
        out in the first of those the player takes its codec in (`PlayerProtocol.deliveries_for`)
        that it can, else as a stream without a length (`Delivery.STREAM`): a live HLS stream
        for a player that takes the codec only as HLS. What the first request for the audio of
        an item is answered with stands for the rest of the playback session of its queue. An
        item that goes out as a file or an HLS stream plays without the fade-in of a resume.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        :param output_codec: The codec the stream is encoded in for the player, None for
            the codec the item is streamed in to it.
        :param requested_format: The format a request for the item is answered in, for the
            route that answers it. Whoever asks without one, before that request, gets the
            answer the request for its audio is expected to get: a podcast episode whose
            source is not open yet counts as one whose source tells its length.
        :param settles: Whether that request is one for the audio of the item. A probe
            settles nothing.
        """
        if queue_item.media_type not in FILE_MEDIA_TYPES:
            return Delivery.STREAM
        if output_codec is None:
            output_codec = self._item_codec(player, queue_item)
        deliveries = _deliveries_in_parts(player, output_codec)
        if not deliveries or not (queue := self.mass.player_queues.get(queue_item.queue_id)):
            return Delivery.STREAM
        # an item that is passed through has no mixes
        if not self.passes_through(player, queue_item) and self._plays_again_with_its_mixes(
            queue, queue_item
        ):
            # asked every time: the item plays again within the session its answer stands for
            choice = Delivery.STREAM
        else:
            stored = self.delivery_choice(queue_item.queue_id, queue_item.queue_item_id)
            if stored is not None:
                return stored if stored in deliveries else Delivery.STREAM
            choice = next(
                (
                    delivery
                    for delivery in deliveries
                    if self._can_deliver(
                        delivery, player, queue, queue_item, output_codec, requested_format
                    )
                ),
                Delivery.STREAM,
            )
        if settles and requested_format is not None:
            self._settle_delivery(queue_item.queue_id, queue_item.queue_item_id, choice)
            if choice != Delivery.STREAM and queue_item.streamdetails is not None:
                # the player reads the item from many positions, each of which would fade in
                queue_item.streamdetails.fade_in = False
        return choice

    def serves_as_file(
        self,
        player: PlayerProtocol,
        queue_item: QueueItem,
        output_codec: ContentType | None = None,
        requested_format: AudioFormat | None = None,
        settles: bool = True,
    ) -> bool:
        """
        Return whether the single item stream of a queue item is served to a player as a file.

        See `item_delivery`.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        :param output_codec: The codec the stream is encoded in for the player, None for
            the codec the item is streamed in to it.
        :param requested_format: The format a request for the item is answered in, for the
            route that answers it.
        :param settles: Whether that request is one for the audio of the item.
        """
        return (
            self.item_delivery(player, queue_item, output_codec, requested_format, settles)
            == Delivery.FILE
        )

    def serves_in_parts(self, player: PlayerProtocol, queue_item: QueueItem) -> bool:
        """
        Return whether a queue item is served to a player in parts it asks for itself.

        That is as a file or as an HLS stream with its length (see `item_delivery`): the
        player can pause, resume and seek in the item by itself.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        """
        return self.item_delivery(player, queue_item) != Delivery.STREAM

    def pauses_in_place(self, player: PlayerProtocol, queue_item: QueueItem) -> bool:
        """
        Return whether a player resumes a queue item by itself after a pause.

        That is an item served in parts (see `serves_in_parts`), and any item but a radio
        station that goes out as a live HLS stream, which waits for its player. A radio
        station runs on while its player pauses: a pause there is a stop.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        """
        if queue_item.media_type == MediaType.RADIO:
            return False
        codec = self._item_codec(player, queue_item)
        delivery = self.item_delivery(player, queue_item, codec)
        return delivery != Delivery.STREAM or self.streams_as_hls(player, codec)

    def sent_in_parts(self, queue_id: str, queue_item_id: str) -> bool:
        """
        Return whether a queue item went out in parts the player asks for itself.

        That is as a file or as an HLS stream with its length, in the session its queue plays
        in now.

        :param queue_id: The queue the item is on.
        :param queue_item_id: The queue item.
        """
        return self.delivery_choice(queue_id, queue_item_id) in (Delivery.FILE, Delivery.HLS)

    def source_is_lossy(
        self,
        media_type: MediaType,
        queue_id: str | None,
        queue_item_id: str | None,
        session_id: str | None,
    ) -> bool:
        """
        Return whether an item of a queue follows its source and counts as lossy audio.

        A radio station, a podcast episode and an audiobook follow their source. The codec
        the stream details of an item name when it is first asked about in a playback
        session stands for the rest of that session, so the item keeps the codec, and with
        it the stream url, a player got. While they name none, a podcast episode counts as
        lossy and nothing stands.

        :param media_type: The type of the media to stream.
        :param queue_id: The queue the item is on, if it is on one.
        :param queue_item_id: The queue item, if the media is one.
        :param session_id: The playback session the item is streamed in, None for the one
            its queue plays in now.
        """
        if (
            media_type not in (MediaType.RADIO, MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK)
            or not queue_id
            or not queue_item_id
        ):
            return False
        queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
        current_session_id = queue_data.session_id if queue_data is not None else None
        known = _session_choices(
            self._lossy_sources, queue_id, session_id or current_session_id, current_session_id
        )
        if (is_lossy := known.get(queue_item_id)) is not None:
            return is_lossy
        queue_item = self.mass.player_queues.get_item(queue_id, queue_item_id)
        # the stream details of an item are loaded once it starts or is up next; an item
        # that starts has been probed by then, so the codec it really sends is known
        streamdetails = queue_item.streamdetails if queue_item is not None else None
        codec = ContentType.UNKNOWN
        if streamdetails is not None:
            audio_format = streamdetails.audio_format
            codec = (
                audio_format.codec_type
                if audio_format.codec_type != ContentType.UNKNOWN
                else audio_format.content_type
            )
        if codec == ContentType.UNKNOWN:
            # nothing stands for the session on a codec that is not known yet. A podcast
            # episode is compressed audio in practice, any other item is not known to be
            return media_type == MediaType.PODCAST_EPISODE
        is_lossy = known[queue_item_id] = codec in LOSSY_SOURCE_CODECS
        return is_lossy

    def multi_channel_codec(
        self,
        player: PlayerProtocol,
        codec: ContentType,
        queue_id: str | None,
        queue_item_id: str | None,
        session_id: str | None,
    ) -> ContentType:
        """
        Return the codec the single item stream of a queue item goes out in, by its channels.

        A player can list the 5.1 or 7.1 layout its output channels setting asks for in
        another codec than the one it is streamed in. An item whose source has more than two
        channels then goes out in the first codec of its playable formats that gives its
        stream that layout (see `StreamsAudio.stream_channel_count`), when the item goes out
        with its length in that codec (see `item_delivery`). Any other item keeps its codec.
        What the stream details of an item give when it is first asked about in a playback
        session stands for the rest of that session, so the item keeps the codec, and with
        it the stream url, a player got. An item without stream details keeps its codec, and
        nothing stands. An item that is passed through goes out in its own codec.

        :param player: The player that fetches the stream.
        :param codec: The codec the item is streamed in otherwise.
        :param queue_id: The queue the item is on, if it is on one.
        :param queue_item_id: The queue item, if the media is one.
        :param session_id: The playback session the item is streamed in, None for the one
            its queue plays in now.
        """
        if not queue_id or not queue_item_id:
            return codec
        queue_item = self.mass.player_queues.get_item(queue_id, queue_item_id)
        if queue_item is not None and self.passes_through(player, queue_item):
            passthrough = self.streams.audio.passthrough_files.get(queue_item.streamdetails)
            assert passthrough is not None  # for type checking
            return passthrough.passthrough_format.codec
        if not (layout_codecs := _wider_codecs(player, codec)):
            return codec
        queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
        current_session_id = queue_data.session_id if queue_data is not None else None
        known = _session_choices(
            self._multi_channel_codecs,
            queue_id,
            session_id or current_session_id,
            current_session_id,
        )
        if queue_item_id in known:
            return known[queue_item_id] or codec
        if queue_item is None or (streamdetails := queue_item.streamdetails) is None:
            return codec
        audio = self.streams.audio
        chosen: ContentType | None = None
        if (
            arriving_audio_format(streamdetails).channels > 2
            and audio.stream_channel_count(player, codec) == 2
        ):
            chosen = next(
                (
                    layout_codec
                    for layout_codec in layout_codecs
                    if audio.stream_channel_count(player, layout_codec) > 2
                    and self.item_delivery(player, queue_item, layout_codec) != Delivery.STREAM
                ),
                None,
            )
        known[queue_item_id] = chosen
        return chosen or codec

    def passes_through(self, player: PlayerProtocol, queue_item: QueueItem) -> bool:
        """
        Return whether a queue item is passed through to a player.

        That is a local file in a format the player decodes itself and its setting asks for
        (see `PassthroughFiles.identify`), when the player plays alone and gets each item as an
        HLS stream with its length, at normal speed and without an audio overlay or a fade from
        the item before. Its audio is then never decoded here: it has no crossfade, no DSP and
        no volume normalization. The first answer in a playback session stands for the rest of
        that session, apart from a player that gets company: a player that shares its stream
        with others gets no item passed through.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        """
        if (
            passthrough := self.streams.audio.passthrough_files.get(queue_item.streamdetails)
        ) is None:
            return False
        if (queue_data := self.mass.player_queues.queue_data_or_none(queue_item.queue_id)) is None:
            return False
        session_id = queue_data.session_id
        known = _session_choices(
            self._passthrough_choices, queue_item.queue_id, session_id, session_id
        )
        if (plays := known.get(queue_item.queue_item_id)) is None:
            plays = known[queue_item.queue_item_id] = self._can_pass_through(
                player, queue_data.queue, queue_item, passthrough
            )
        return plays and self._takes_channels_of(player, passthrough)

    def hls_codec(
        self, player: PlayerProtocol, queue_item: QueueItem, url_codec: ContentType
    ) -> ContentType:
        """
        Return the codec a queue item goes out in for a request for a part of its HLS stream.

        That is the codec of the item itself (see `multi_channel_codec`), when the player takes
        that as HLS, and else the one its url names. A url can be made before the stream details
        of its item are loaded, and one that names a queue position plays the item that is there
        when it is fetched.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries, with its stream details.
        :param url_codec: The codec the url of the request names.
        """
        codec = self._item_codec(player, queue_item)
        if codec in HLS_CODECS and Delivery.HLS in player.deliveries_for(codec):
            return codec
        return url_codec

    def streams_as_hls(self, player: PlayerProtocol | None, codec: ContentType) -> bool:
        """
        Return whether a stream without a length goes out to a player as a live HLS stream.

        That is to a player that takes the codec as HLS, and not as a stream.

        :param player: The player that fetches the stream.
        :param codec: The codec the stream is encoded in.
        """
        if player is None or codec not in HLS_CODECS:
            return False
        deliveries = player.deliveries_for(codec)
        return Delivery.HLS in deliveries and Delivery.STREAM not in deliveries

    def goes_out_as_hls(
        self, player: PlayerProtocol, delivery: Delivery, codec: ContentType
    ) -> bool:
        """
        Return whether a queue item goes out to a player as an HLS stream, with its length or live.

        :param player: The player that fetches the stream.
        :param delivery: How the item is handed to the player (see `item_delivery`).
        :param codec: The codec the stream is encoded in.
        """
        return delivery == Delivery.HLS or (
            delivery == Delivery.STREAM and self.streams_as_hls(player, codec)
        )

    def delivery_choice(self, queue_id: str, queue_item_id: str) -> Delivery | None:
        """
        Return how a queue item goes out, if that was settled.

        :param queue_id: The queue the item is on.
        :param queue_item_id: The queue item.
        :return: The choice made in the playback session the queue plays in now, None when
            nothing settled it in that session.
        """
        record = self._delivery_choices.get(queue_id)
        if record is None or queue_item_id not in record[1]:
            return None
        if record[0] != self.mass.player_queues.queue_data(queue_id).session_id:
            return None
        return record[1][queue_item_id]

    def _item_codec(self, player: PlayerProtocol, queue_item: QueueItem) -> ContentType:
        """
        Return the codec the single item stream of a queue item is encoded in for a player.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        """
        source_is_lossy = self.source_is_lossy(
            queue_item.media_type, queue_item.queue_id, queue_item.queue_item_id, None
        )
        return self.multi_channel_codec(
            player,
            player.output_codec_for(queue_item.media_type, source_is_lossy),
            queue_item.queue_id,
            queue_item.queue_item_id,
            None,
        )

    def _can_pass_through(
        self,
        player: PlayerProtocol,
        queue: PlayerQueue,
        queue_item: QueueItem,
        passthrough: PassthroughFile,
    ) -> bool:
        """
        Return whether a queue item can be passed through to a player as things are now.

        :param player: The player that fetches the stream.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item the stream carries.
        :param passthrough: The file of the item.
        """
        audio = self.streams.audio
        return (
            passthrough.passthrough_format in selected_passthrough_formats(audio, player)
            and self._takes_channels_of(player, passthrough)
            and not player.flow_mode
            and not overlay_active(queue)
            and not audio.fade_into_pending(queue.queue_id, queue_item.queue_item_id)
            and Delivery.HLS in player.deliveries_for(passthrough.passthrough_format.codec)
            and self._can_be_served_in_parts(
                player, queue, queue_item, at_request=True, delivery=Delivery.HLS
            )
        )

    def _takes_channels_of(self, player: PlayerProtocol, passthrough: PassthroughFile) -> bool:
        """
        Return whether the stream of a player has the channels of a file at this moment.

        :param player: The player that fetches the stream.
        :param passthrough: The file.
        """
        passthrough_format = passthrough.passthrough_format
        return (
            self.streams.audio.stream_channel_count(player, passthrough_format.codec)
            == passthrough_format.channels
        )

    def _can_deliver(
        self,
        delivery: Delivery,
        player: PlayerProtocol,
        queue: PlayerQueue,
        queue_item: QueueItem,
        output_codec: ContentType,
        requested_format: AudioFormat | None,
    ) -> bool:
        """
        Return whether a queue item can be handed to a player as a file or an HLS stream.

        :param delivery: FILE or HLS.
        :param player: The player that fetches the stream.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item the stream carries.
        :param output_codec: The codec the stream is encoded in for the player.
        :param requested_format: The format a request for the item is answered in, if one
            is being answered.
        """
        at_request = requested_format is not None
        if not self._can_be_served_in_parts(player, queue, queue_item, at_request, delivery):
            return False
        return delivery != Delivery.FILE or self._fits_in_file(
            player, queue_item, output_codec, requested_format
        )

    def _can_be_served_in_parts(
        self,
        player: PlayerProtocol,
        queue: PlayerQueue,
        queue_item: QueueItem,
        at_request: bool,
        delivery: Delivery,
    ) -> bool:
        """
        Return whether the audio of a queue item can be cut into a file or HLS segments.

        :param player: The player that fetches the stream.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item the stream carries.
        :param at_request: Whether a request for the item is being answered. Before it, an
            episode whose source can still tell its length counts as one that does.
        :param delivery: FILE or HLS.
        """
        if not queue_item.duration or queue_item.extra_attributes.get("playback_speed", 1.0) != 1.0:
            return False
        # the duration a feed lists for an episode leaves out the ads its host adds: the
        # length to declare is only known once its source told how long its audio is. The
        # request for its audio waits for a source that is not open yet
        if queue_item.media_type == MediaType.PODCAST_EPISODE and not (
            source_length_is_known(queue_item)
            or (not at_request and source_length_is_pending(queue_item))
        ):
            return False
        # a file with a mix ends where the mix takes over, short of the size it declared. An
        # HLS stream lists a short silence for every segment past the end of its audio
        if (
            delivery == Delivery.FILE
            and PlaybackQuirk.REQUIRES_COMPLETE_FILES in player.playback_quirks
            and (
                self.streams.audio.fade_into_pending(queue.queue_id, queue_item.queue_item_id)
                or (
                    item_stream_mix_refusal(player) is None
                    and self._fades_into_next_item(queue, queue_item)
                )
            )
        ):
            return False
        streamdetails = queue_item.streamdetails
        return streamdetails is None or (
            streamdetails.allow_seek and streamdetails.tail_overlap is None
        )

    def _fades_into_next_item(self, queue: PlayerQueue, queue_item: QueueItem) -> bool:
        """
        Return whether a queue item mixes its end into the item after it, which only a track does.

        :param queue: The queue the item plays on.
        :param queue_item: The queue item.
        """
        return (
            queue_item.media_type == MediaType.TRACK
            and self.streams.get_crossfade_mode(queue) != CrossfadeMode.DISABLED
        )

    def _plays_again_with_its_mixes(self, queue: PlayerQueue, queue_item: QueueItem) -> bool:
        """
        Return whether a queue item comes around again while the file of its play before is kept.

        It would get that file again, with the mixes of the play before in it.

        :param queue: The queue the item plays on.
        :param queue_item: The queue item.
        """
        returns_soon = queue.repeat_mode == RepeatMode.ONE or (
            queue.repeat_mode == RepeatMode.ALL and queue.items <= MAX_KEPT_MIXES_PER_PLAYER
        )
        return returns_soon and (
            self._fades_into_next_item(queue, queue_item)
            or self.streams.audio.fade_into_pending(queue.queue_id, queue_item.queue_item_id)
        )

    def _fits_in_file(
        self,
        player: PlayerProtocol,
        queue_item: QueueItem,
        output_codec: ContentType,
        requested_format: AudioFormat | None,
    ) -> bool:
        """
        Return whether a file in the format a queue item is sent in can hold its audio.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item, with a known duration.
        :param output_codec: The codec the stream is encoded in for the player.
        :param requested_format: The format a request for the item is answered in. Without
            one the format the item will be sent in is taken, and the largest format the
            player takes for an item whose stream details are not loaded yet.
        """
        if output_codec != ContentType.WAV:
            return True
        assert queue_item.duration is not None
        streamdetails = queue_item.streamdetails
        if requested_format is not None:
            output_format = requested_format
        elif streamdetails is not None:
            output_format = self.streams.audio.item_output_format(
                output_codec, player, streamdetails
            )
        else:
            sample_rate, bit_depth = max(
                player.get_supported_sample_rates(output_codec),
                key=lambda rate: rate[0] * pcm_container_bit_depth(rate[1]),
            )
            output_format = AudioFormat(
                content_type=output_codec,
                sample_rate=sample_rate,
                bit_depth=pcm_container_bit_depth(bit_depth),
            )
        if streamdetails is None:
            # all that is known of the item is the duration it lists
            frames = round((queue_item.duration + 1) * output_format.sample_rate)
        else:
            frames = declared_frames(queue_item, output_format.sample_rate)
        return fits_in_file(frames, output_format)

    def _settle_delivery(self, queue_id: str, queue_item_id: str, delivery: Delivery) -> None:
        """
        Settle how a queue item goes out, for the playback session the queue plays in now.

        :param queue_id: The queue the item is on.
        :param queue_item_id: The queue item.
        :param delivery: How the item goes out.
        """
        session_id = self.mass.player_queues.queue_data(queue_id).session_id
        choices = _session_choices(self._delivery_choices, queue_id, session_id, session_id)
        choices[queue_item_id] = delivery


def item_stream_mix_refusal(player: PlayerProtocol) -> str | None:
    """
    Return why the stream of a single queue item does not mix its end into the next item.

    None when it does: on a player that plays gapless, with a playback method that mixes item
    boundaries.

    :param player: The player that plays the item.
    """
    if PlayerFeature.GAPLESS_PLAYBACK not in player.supported_features:
        return "does not play gapless"
    if not player.mixes_item_boundaries:
        return "does not mix tracks with its playback method"
    return None


def multi_channel_codecs(player: PlayerProtocol, codec: ContentType) -> list[ContentType]:
    """
    Return the codecs an item with more than two channels can go out in instead of a codec.

    Whether it does depends on the item as well (see `ItemDelivery.multi_channel_codec`).

    :param player: The player.
    :param codec: The codec the item is streamed in otherwise.
    """
    return [
        layout_codec
        for layout_codec in _wider_codecs(player, codec)
        if _deliveries_in_parts(player, layout_codec)
    ]


def _deliveries_in_parts(player: PlayerProtocol, codec: ContentType) -> list[Delivery]:
    """
    Return the ways a player can be handed an item in a codec with its length declared.

    :param player: The player.
    :param codec: The codec.
    """
    return [
        delivery
        for delivery in player.deliveries_for(codec)
        if delivery != Delivery.STREAM and codec in _DELIVERY_CODECS[delivery]
    ]


def _wider_codecs(player: PlayerProtocol, codec: ContentType) -> list[ContentType]:
    """
    Return the codecs a player lists a 5.1 or 7.1 layout in that it does not list for a codec.

    :param player: The player.
    :param codec: The codec.
    """
    codec_channels = {
        count
        for playable in player.playable_formats
        if playable.codec == codec
        for count in playable.channels
    }
    return [
        playable.codec
        for playable in player.playable_formats
        if any(
            count in MULTI_CHANNEL_LAYOUTS and count not in codec_channels
            for count in playable.channels
        )
    ]


def _session_choices[ChoiceT](
    choices: dict[str, tuple[str | None, dict[str, ChoiceT]]],
    queue_id: str,
    session_id: str | None,
    current_session_id: str | None,
) -> dict[str, ChoiceT]:
    """
    Return what a playback session decided once for the items of its queue, by item id.

    Only the session a queue plays in now takes the place of the one before it: what is
    decided for any other session is not kept.

    :param choices: What the sessions decided, by queue.
    :param queue_id: The queue.
    :param session_id: The playback session.
    :param current_session_id: The playback session the queue plays in now.
    """
    record = choices.get(queue_id)
    if record is not None and record[0] == session_id:
        return record[1]
    if session_id != current_session_id:
        return {}
    choices[queue_id] = (session_id, {})
    return choices[queue_id][1]
