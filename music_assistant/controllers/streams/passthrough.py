"""
Audio passthrough: local files that go to a player as they are, as it decodes the format itself.

Such a format carries more than its decoded channels: a decoder on this side drops the Atmos
layer of Dolby Digital Plus. The compressed frames of the file are copied into the segments of
an HLS stream instead, so nothing is decoded, changed or encoded.
"""

from __future__ import annotations

import os
import weakref
from contextlib import aclosing
from dataclasses import dataclass, replace
from pathlib import PurePath
from typing import TYPE_CHECKING, Final

from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.hls_stream import Mp4Splitter
from music_assistant.helpers.ffmpeg import (
    DOLBY_DIGITAL_CODECS,
    get_ffmpeg_stream,
    probe_audio_stream,
    spatial_format_from_profile,
)
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.audio import StreamsAudio
    from music_assistant.models.player_protocol import PlayerProtocol


@dataclass(frozen=True)
class PassthroughFormat:
    """An audio format that can be passed through to a player, as ffprobe names it."""

    # the value of the format in the setting of a player, which is stored
    format_id: str
    codec: ContentType
    profile: str
    sample_rate: int
    channels: int
    # of the files that can hold the format, in lower case: no other file is probed for it
    extensions: frozenset[str]
    # how the multivariant playlist of an HLS stream names the format, its codec and its channels
    name: str
    hls_codec: str
    hls_channels: str


PASSTHROUGH_FORMATS: Final = (
    PassthroughFormat(
        format_id="dolby_atmos",
        codec=ContentType.EAC3,
        profile="Dolby Digital Plus + Dolby Atmos",
        sample_rate=48000,
        channels=6,
        extensions=frozenset({"m4a", "mp4", "mka", "ec3", "ac3", "ts", "m2ts", "mpg", "mpeg"}),
        name="Dolby Atmos",
        hls_codec="ec-3",
        hls_channels="16/JOC",
    ),
)

# Seconds before its first frame a copy opens the file at. A container can only be entered at
# certain points, and the frames from there up to the first one are dropped.
_RUN_IN_SECONDS: Final[int] = 10


@dataclass(frozen=True)
class PassthroughFile:
    """The audio of a local file that can be passed through."""

    passthrough_format: PassthroughFormat
    # the format as it is reported to clients
    audio_format: AudioFormat
    # number of compressed frames
    frames: int

    @property
    def frame_samples(self) -> int:
        """Return the samples of a compressed frame, per channel."""
        return DOLBY_DIGITAL_CODECS[self.passthrough_format.codec].frame_samples

    def frame_at(self, seconds: float) -> int:
        """
        Return the number of the compressed frame that plays at a position.

        :param seconds: The position in the file.
        """
        return min(
            int(seconds * self.passthrough_format.sample_rate) // self.frame_samples,
            self.frames - 1,
        )


class PassthroughFiles:
    """The local files that can be passed through, each kept as long as the stream details of it."""

    def __init__(self, audio: StreamsAudio) -> None:
        """
        Initialize the registry.

        :param audio: Opens the files.
        """
        self._audio = audio
        # by the id of the stream details, None for a file in no such format; an entry leaves
        # with its stream details
        self._files: dict[int, PassthroughFile | None] = {}

    def get(self, streamdetails: StreamDetails | None) -> PassthroughFile | None:
        """
        Return the file of an item when it was identified as one that can be passed through.

        :param streamdetails: The stream details of the item.
        """
        return self._files.get(id(streamdetails)) if streamdetails is not None else None

    async def identify(self, streamdetails: StreamDetails) -> PassthroughFile | None:
        """
        Find out whether the audio of an item is a local file that can be passed through.

        The stream details of such an item get the format its file really has.

        :param streamdetails: The stream details of the item.
        """
        key = id(streamdetails)
        if key not in self._files:
            passthrough = await self._probe(streamdetails)
            self._files[key] = passthrough
            weakref.finalize(streamdetails, self._files.pop, key, None)
            if passthrough is not None:
                streamdetails.audio_format = replace(passthrough.audio_format)
        return self._files[key]

    async def copy(
        self,
        streamdetails: StreamDetails,
        passthrough: PassthroughFile,
        first_frame: int,
        output_args: list[str],
    ) -> AsyncGenerator[bytes]:
        """
        Yield the audio of an identified file, untouched, as fragmented MP4.

        :param streamdetails: The stream details of the item.
        :param passthrough: The file.
        :param first_frame: Number of the compressed frame to start at, 0 for the first.
        :param output_args: Extra ffmpeg output arguments, such as the length of a fragment.
        :raises AudioError: If the file can not be read.
        """
        input_args: list[str] = []
        if first_frame:
            frame_seconds = passthrough.frame_samples / passthrough.passthrough_format.sample_rate
            opened_at = max(first_frame * frame_seconds - _RUN_IN_SECONDS, 0.0)
            # half a frame early, as containers round the times of their frames
            dropped = (first_frame - 0.5) * frame_seconds - opened_at
            input_args = ["-ss", f"{opened_at:.6f}"]
            output_args = ["-ss", f"{dropped:.6f}", *output_args]
        # in and out are the same audio: MP4 without a codec is a copy of the frames
        copy_format = AudioFormat(
            content_type=ContentType.MP4,
            sample_rate=passthrough.passthrough_format.sample_rate,
            channels=passthrough.passthrough_format.channels,
        )
        path, fds = await self._open(streamdetails)
        try:
            async with aclosing(
                get_ffmpeg_stream(
                    audio_input=path,
                    input_format=copy_format,
                    output_format=copy_format,
                    extra_input_args=input_args,
                    extra_output_args=output_args,
                    pass_fds=fds,
                )
            ) as copied:
                async for chunk in copied:
                    yield chunk
        finally:
            for fd in fds:
                os.close(fd)

    async def init_segment(
        self, streamdetails: StreamDetails, passthrough: PassthroughFile
    ) -> bytes:
        """
        Return the init segment that goes with every copy of an identified file.

        :param streamdetails: The stream details of the item.
        :param passthrough: The file.
        :raises AudioError: If the file can not be read.
        """
        splitter = Mp4Splitter()
        # the segment describes the first frame, so a copy of that frame is enough
        async with aclosing(self.copy(streamdetails, passthrough, 0, ["-frames:a", "1"])) as copied:
            async for chunk in copied:
                splitter.feed(chunk)
        if not splitter.init_complete:
            raise AudioError(f"No audio in {streamdetails.uri}")
        return bytes(splitter.init)

    async def _probe(self, streamdetails: StreamDetails) -> PassthroughFile | None:
        """
        Return the audio of a local file when it is in a format that can be passed through.

        :param streamdetails: The stream details of the item.
        """
        if not self._is_local_file(streamdetails):
            return None
        assert isinstance(streamdetails.path, str)
        extension = PurePath(streamdetails.path).suffix.removeprefix(".").lower()
        # a probe reads the file, which can take seconds on a slow network share
        candidates = [
            passthrough_format
            for passthrough_format in PASSTHROUGH_FORMATS
            if extension in passthrough_format.extensions
        ]
        if not candidates:
            return None
        try:
            path, fds = await self._open(streamdetails)
        except AudioError:
            # the stream of the item reports it
            return None
        try:
            info = await probe_audio_stream(path, pass_fds=fds)
        finally:
            for fd in fds:
                os.close(fd)
        if info is None or not info.duration:
            return None
        for passthrough_format in candidates:
            if (info.codec, info.profile, info.sample_rate, info.channels) != (
                passthrough_format.codec,
                passthrough_format.profile,
                passthrough_format.sample_rate,
                passthrough_format.channels,
            ):
                continue
            frame_samples = DOLBY_DIGITAL_CODECS[passthrough_format.codec].frame_samples
            return PassthroughFile(
                passthrough_format,
                replace(
                    streamdetails.audio_format,
                    codec_type=passthrough_format.codec,
                    sample_rate=passthrough_format.sample_rate,
                    channels=passthrough_format.channels,
                    bit_rate=info.bit_rate or streamdetails.audio_format.bit_rate,
                    spatial_format=spatial_format_from_profile(info.profile),
                ),
                # an encoder can start ahead of its audio, which the length of a file leaves out
                frames=max(
                    round(info.duration * passthrough_format.sample_rate / frame_samples), 1
                ),
            )
        return None

    def _is_local_file(self, streamdetails: StreamDetails) -> bool:
        """
        Return whether an item is a track in one file of a provider without a streaming service.

        :param streamdetails: The stream details of the item.
        """
        # never of a streaming service: its audio is not handed on as it came, see the usage
        # policy
        provider = self._audio.mass.get_provider(streamdetails.provider, return_unavailable=True)
        return (
            streamdetails.media_type == MediaType.TRACK
            and streamdetails.stream_type == StreamType.LOCAL_FILE
            and isinstance(streamdetails.path, str)
            and isinstance(provider, MusicProvider)
            and not provider.is_streaming_provider
        )

    async def _open(self, streamdetails: StreamDetails) -> tuple[str, tuple[int, ...]]:
        """
        Return the input ffmpeg reads a file from, with the descriptor the caller must close.

        :param streamdetails: The stream details of the item.
        :raises AudioError: If the provider does not open the file, or can not.
        """
        assert isinstance(streamdetails.path, str)
        (path,), fds = await self._audio.open_local_files(streamdetails, [streamdetails.path])
        if not fds:
            # the path leads to a file on another system
            raise AudioError(f"{streamdetails.uri} is not a local file")
        return path, fds


def playable_passthrough_formats(player: PlayerProtocol) -> list[PassthroughFormat]:
    """
    Return the formats that can be passed through to a player.

    :param player: The player.
    """
    return [
        passthrough_format
        for passthrough_format in PASSTHROUGH_FORMATS
        if any(
            playable.passthrough
            and playable.codec == passthrough_format.codec
            and passthrough_format.channels in playable.channels
            for playable in player.playable_formats
        )
    ]


def selected_passthrough_formats(
    audio: StreamsAudio, player: PlayerProtocol
) -> list[PassthroughFormat]:
    """
    Return the formats that can be passed through to a player and that its setting asks for.

    :param audio: Reads the setting.
    :param player: The player.
    """
    if not (playable := playable_passthrough_formats(player)):
        return []
    selected = audio.get_passthrough_format_ids(player)
    return [
        passthrough_format
        for passthrough_format in playable
        if passthrough_format.format_id in selected
    ]
