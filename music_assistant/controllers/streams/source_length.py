"""
The length of an item's audio, and whether the audio a stream delivered proves it.

Which length a stream goes by (the item's own, the one ffmpeg reads from the source or one an
earlier stream measured), and whether a stream that ended delivered the whole item.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import MediaType

if TYPE_CHECKING:
    import asyncio

    from music_assistant_models.player_queue import PlayLogEntry
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.helpers.ffmpeg import FFMpeg

# A full playthrough ends slightly short of the metadata length, so only a larger
# shortfall counts as a source that stopped early.
DURATION_SHORTFALL_SECONDS = 2.0
DURATION_SHORTFALL_RATIO = 0.01
DURATION_SHORTFALL_MAX_SECONDS = 10.0
# A length ffmpeg estimated from the stream (a bitrate guess for a feed without a header)
# is only that accurate.
DURATION_ESTIMATE_RATIO = 0.2
# A header rounds the length of its audio to whole seconds or is a little off, so one that
# reports a length further than this from the measured one is the header of other audio
# (a replaced file, another version of the track).
MEASURED_LENGTH_TOLERANCE_SECONDS = 1.0


def delivered_media_covers_item(
    streamdetails: StreamDetails,
    delivered_seconds: float,
    source_duration: float | None = None,
    *,
    duration_estimated: bool = False,
    resumed: bool = False,
) -> bool:
    """
    Return whether the delivered audio matches the item's length.

    :param streamdetails: The item's stream details.
    :param delivered_seconds: Media-time delivered, counted from the start of the item.
    :param source_duration: The length the source itself reports, when it does.
    :param duration_estimated: Whether the item's length is the source's estimate.
    :param resumed: Whether the item was resumed by a seek, so where the delivered audio
        started is only as exact as that seek.
    """
    lengths = [length for length in (streamdetails.duration, source_duration) if length]
    if not lengths:
        return True
    if resumed and streamdetails.duration:
        # a seek that landed early or was ignored delivers more than the item holds
        if delivered_seconds > streamdetails.duration + _duration_tolerance(
            streamdetails.duration, estimated=duration_estimated
        ):
            return False
    return any(
        delivered_seconds >= length - _duration_tolerance(length, estimated=duration_estimated)
        for length in lengths
    )


def take_source_length(
    streamdetails: StreamDetails,
    ffmpeg_proc: FFMpeg,
    *,
    approximate_seek: bool,
) -> bool:
    """
    Take the length ffmpeg read from the source where the item's own is missing or off.

    A podcast episode takes it whenever it is longer than the listed one.

    :param streamdetails: The item's stream details.
    :param ffmpeg_proc: The process that has read the source's header.
    :param approximate_seek: Whether ffmpeg resumed the item by a seek by byte offset.
    :return: Whether the length that was taken is only ffmpeg's estimate.
    """
    probed = ffmpeg_proc.parsed_duration
    if probed is None:
        return False
    if not streamdetails.duration:
        # an estimate is no precise length, so it is kept in whole seconds
        streamdetails.duration = int(probed) if ffmpeg_proc.duration_estimated else probed
        return ffmpeg_proc.duration_estimated
    if streamdetails.media_type == MediaType.PODCAST_EPISODE:
        # a feed lists an episode without the ads its host adds, so the audio that plays
        # is longer than listed, and only the source tells by how much
        length = int(probed) if ffmpeg_proc.duration_estimated else probed
        if length > streamdetails.duration:
            streamdetails.duration = length
            return ffmpeg_proc.duration_estimated
    if (
        approximate_seek
        and probed
        and not ffmpeg_proc.duration_estimated
        and abs(probed - streamdetails.duration) > _duration_tolerance(streamdetails.duration)
    ):
        # nothing measured after a seek by byte offset can be trusted, so the length of
        # the file as ffmpeg read it from its header stands in
        streamdetails.duration = probed
    return False


def reported_source_length(ffmpeg_proc: FFMpeg) -> float | None:
    """
    Return the length ffmpeg read from the source, unless it is only ffmpeg's estimate.

    :param ffmpeg_proc: The process that has read the source's header.
    """
    if ffmpeg_proc.duration_estimated:
        return None
    return ffmpeg_proc.parsed_duration or None


def lookup_result(lookup: asyncio.Task[float | None] | None) -> float | None:
    """
    Return the length a lookup found, or None when it found none, failed or still runs.

    :param lookup: The lookup of a remembered length, if one was started.
    """
    if lookup is None or not lookup.done() or lookup.cancelled() or lookup.exception():
        return None
    return lookup.result()


def measured_or_reported_length(measured: float | None, reported: float | None) -> float | None:
    """
    Return the measured length of a source, unless it reports the length of other audio.

    :param measured: The length an earlier stream measured, if any.
    :param reported: The length the source itself reports, when it does.
    :return: The measured length, or the reported one when none was measured or the two
        are too far apart to be of the same audio.
    """
    if measured and (
        reported is None or abs(reported - measured) <= MEASURED_LENGTH_TOLERANCE_SECONDS
    ):
        return measured
    return reported


def confirmed_source_length(ffmpeg_proc: FFMpeg, delivered_seconds: float) -> float | None:
    """
    Return the length ffmpeg read from the source, where a finished stream can be judged by it.

    :param ffmpeg_proc: The process that has read the source.
    :param delivered_seconds: Media-time delivered, counted from the start of the item.
    """
    length = ffmpeg_proc.parsed_duration
    if (
        length
        and ffmpeg_proc.duration_estimated
        and abs(delivered_seconds - length) > _duration_tolerance(length)
    ):
        # an estimate is exact at a constant bitrate and far off otherwise, so it only
        # counts when the delivered audio ends on it
        return None
    return length


def apply_measured_duration(
    streamdetails: StreamDetails,
    delivered_seconds: float,
    *,
    queue_item: QueueItem | None = None,
    play_log_entry: PlayLogEntry | None = None,
    source_duration: float | None = None,
    duration_estimated: bool = False,
    resumed: bool = False,
) -> float | None:
    """
    Apply the measured length to the item, unless it does not match what the item holds.

    :param streamdetails: The item's stream details.
    :param delivered_seconds: Media-time delivered, counted from the start of the item.
    :param queue_item: The queue item to update as well.
    :param play_log_entry: The play log entry to update as well.
    :param source_duration: The length the source itself reports, when it does.
    :param duration_estimated: Whether the item's length is the source's estimate.
    :param resumed: Whether the item was resumed by a seek.
    :return: The length that was applied, or None when the measured one was refused.
    """
    if not delivered_media_covers_item(
        streamdetails,
        delivered_seconds,
        source_duration,
        duration_estimated=duration_estimated,
        resumed=resumed,
    ):
        return None
    streamdetails.duration = round(delivered_seconds, 3)
    # propagate accurate duration to queue_item so UI displays it
    if queue_item is not None:
        queue_item.duration = streamdetails.duration
    if play_log_entry is not None:
        play_log_entry.duration = streamdetails.duration
    return streamdetails.duration


def source_length_is_known(queue_item: QueueItem) -> bool:
    """
    Return whether the source of a queue item has told how long its audio is.

    It has once it was read to its end, or once it reported a length: one its provider
    gave, one an earlier stream measured, or one ffmpeg read from it, be it an estimate.

    :param queue_item: The queue item.
    """
    streamdetails = queue_item.streamdetails
    buffer = streamdetails.buffer if streamdetails is not None else None
    return buffer is not None and bool(
        (buffer.eof and not buffer.has_error) or buffer.source_duration or buffer.source_length_read
    )


def source_length_is_pending(queue_item: QueueItem) -> bool:
    """
    Return whether the source of a queue item can still tell how long its audio is.

    It can until it was opened: a source that delivers audio has told its length, or has
    none to tell.

    :param queue_item: The queue item.
    """
    streamdetails = queue_item.streamdetails
    buffer = streamdetails.buffer if streamdetails is not None else None
    return not source_length_is_known(queue_item) and (buffer is None or not buffer.ready.is_set())


def _duration_tolerance(length: float, *, estimated: bool = False) -> float:
    """
    Return how far a full playthrough may end from the given length.

    :param length: The length in seconds.
    :param estimated: Whether the length is an estimate of the source.
    """
    tolerance = min(
        DURATION_SHORTFALL_MAX_SECONDS,
        max(DURATION_SHORTFALL_SECONDS, length * DURATION_SHORTFALL_RATIO),
    )
    if estimated:
        return max(tolerance, length * DURATION_ESTIMATE_RATIO)
    return tolerance
