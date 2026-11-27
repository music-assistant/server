# Streams Controller Architecture

This document provides an overview of the Music Assistant Streams Controller architecture, including audio buffering, streaming pipeline, and smart fades.

## Table of Contents

- [Overview](#overview)
- [Network Architecture](#network-architecture)
- [Inbound Audio](#inbound-audio)
- [Core Components](#core-components)
- [AudioBuffer](#audiobuffer)
- [StreamsAudio](#streamsaudio)
- [Stream Source Selection](#stream-source-selection)
- [Streaming Pipeline](#streaming-pipeline)
- [Audio Analysis](#audio-analysis)
- [Smart Fades](#smart-fades)
- [Audio Overlay](#audio-overlay)
- [Changing the DSP while a stream plays](#changing-the-dsp-while-a-stream-plays)
- [DSP loudness filter](#dsp-loudness-filter)
- [Stream Types](#stream-types)
- [Configuration](#configuration)

## Overview

The Streams Controller is a core controller that manages all audio streaming to players. It provides:
- HTTP streaming endpoints for players on the local network
- Audio buffering with configurable memory usage
- Volume normalization (dynamic, measurement-based, and fixed gain)
- Smart crossfading between tracks
- Flow mode for continuous queue playback
- Audio overlay: a looping sound effect (e.g. rain) mixed into queue playback
- Announcement and plugin source streaming
- Ahead-of-time audio analysis (loudness, smart fades) by analysis providers reading the buffer

## Network Architecture

The streams controller runs its own dedicated HTTP-only webserver on a separate port (default 8097), independent of the main webserver/API. This design is intentional:

- **No SSL/TLS**: Many audio players (especially embedded devices) have limited resources and struggle with SSL handshakes. Since the stream server only runs on the internal network, encryption is unnecessary.
- **No authentication**: Players need to access streams without credentials. Instead, stream URLs include a **session ID** that is validated on each request to prevent stale or invalid stream attempts.
- **Separate port**: Keeps audio streaming isolated from the API, allowing independent scaling and configuration.
- **Reachability probe**: `GET /info` answers with the server id and CORS headers (preflight included), so a browser on the local network can check that the published address leads to this server. The `streams/info` API command reports that address.

## Inbound Audio

Live announcements (`live_announcements.py`) are the one path where audio travels *into* the stream server rather than out of it: a client pushes raw PCM while a user speaks, and it is played on a player as an ordinary announcement.

This splits across both webservers, because neither can do the job alone:

- The **inbound** half is a WebSocket on the main webserver. Audio from a client is a privileged action, so it needs the authentication and the SSL support that the stream server deliberately does not have. Browsers additionally require a secure context to reach a microphone at all, which only the main webserver can offer.
- The **outbound** half is an ordinary stream server route serving the buffered speech as a WAV. The announcement renderer only ever pulls its audio from a URL, so exposing the clip as one keeps live announcements on exactly the same path as every other announcement.

The announcement is dispatched only once the clip is complete, not while it is still being spoken. Players that announce natively need the whole clip up front: AirPlay renders it to a file and schedules a single synchronized instant across every group member from its exact duration, and Sonos needs the duration to know how long the clip runs. Handing them a clip that is still growing gives one player type a head start and truncates another, so every player gets the same finished clip instead.

A session is identified by an unguessable id that appears only in the stream URL, and it is dropped as soon as the announcement has been played.

## Core Components

```
controllers/streams/
  __init__.py          - Package init, exports StreamsController
  controller.py        - StreamsController: HTTP endpoints, public streaming API
  audio.py             - StreamsAudio: audio processing, stream acquisition, DSP/filters
  audio_processing.py  - AudioProcessingManager: processing details (normalization, DSP, output quality) reported to clients
  stream_sources.py    - Ranking of the copies of a media item (local file, streaming accounts) in the order they are tried
  audio_buffer.py      - AudioBuffer: in-memory PCM audio buffering with seek support
  file_stream.py       - FileStream: a track as a WAV or MP3 file with a declared length, for players that fetch files
  mixed_track.py       - MixedTrack: the stream of a track with the mixes it starts and ends with, kept so a file can be cut from it
  audio_analysis.py    - AudioAnalysisController: analysis storage (audio_analysis.db) and scheduling
  audio_analysis_codec.py - Packed on-disk format of an analysis record (JSON header plus binary array payload)
  audio_analysis_database.py - AudioAnalysisDatabaseMixin: connection, schema version and quarantine of audio_analysis.db
  announcements.py     - AnnouncementRenderer: renders an announcement (chime + clip) once in memory for all its readers
  live_announcements.py - LiveAnnouncementManager: inbound WebSocket for spoken audio, played as an announcement
  constants.py         - Shared constants (buffer sizes, config keys)
  ogg_handler.py       - Chained OGG stream stitching for radio
  smart_fades/         - Smart crossfade planning and mixing
    mixer.py           - SmartFadesMixer: loads both analysis rows, picks the fade, runs the mix
    fades.py           - SmartCrossFade, StandardCrossFade and VoiceOverFade: the ffmpeg mix per mode
    planner/           - Transition planner, pure over the stored analysis (no audio bytes)
      planner.py       - SmartCrossFadePlanner: pipeline, rescue pass, fallbacks, per-transition log line
      context.py       - TransitionContext: per-transition facts (anchors, tier, vocals, kicks, segue facts)
      candidates.py    - Candidate generators and the CandidateFactory that times each spec
      policies.py      - Policies that reject or penalize a candidate
      selection.py     - CandidateSelector: scores every candidate and applies the style rules
      assembly.py      - PlanAssembler (winner EQ), fallback crossfade and emergency handoff factories
    renderer.py        - TransitionRenderer: turns a TransitionPlan into the filter chain and timing
    filters.py         - FFmpeg filters (EQ, time stretch, high-pass sweep, echo out, crossfade)
    models.py          - TransitionPlan, TransitionStyle, TransitionTier and the other data models
    bands.py           - Bar-level band power and kick runs from the stored band envelopes
    structure.py       - Mastered fade-out and coda detection
    vocal.py           - Vocal activity windows and the vocal collision math
    helpers.py         - Shared constants plus energy, beat grid and key helpers
```

Supporting modules in `helpers/`:
- `helpers/audio.py` - Generic audio utilities (PCM helpers, format conversions, silence stripping)
- `helpers/ffmpeg.py` - FFmpeg process management

## AudioBuffer

`AudioBuffer` is the primary interface for all buffered audio streaming. It stores **raw decoded PCM audio** (no filters applied) and serves as the single source of truth for audio data.

### Design Principles

1. **Always-on buffering**: Every queue stream (tracks and radio) goes through an AudioBuffer
2. **Raw PCM only**: The buffer stores decoded audio in original sample rate and bit depth. Filters (volume normalization, playback speed, etc.) are applied when reading via `get_stream()`
3. **Pre-initialization**: Buffers are created and start filling before the player requests the stream, ensuring immediate playback start
4. **Buffer reuse**: Existing valid buffers are reused for seek operations and reconnections
5. **Smart seeking**: Forward seeks within 20 seconds of buffered data wait for the producer; larger seeks trigger a re-fetch at the seek position

### Buffer Modes

- **SEEKABLE** (tracks): Maintains a deque of 1-second PCM chunks with seek support. Old chunks are discarded when the buffer reaches max size, keeping up to 60 seconds (a fifth of the window on the smallest setting) of played audio for skipping back
- **ROLLING** (radio/non-seekable): Short FIFO buffer (~15 seconds) where the consumer pops chunks sequentially

### Key Methods

- `AudioBuffer.get_buffer()` - Static factory that creates or reuses a buffer. Reads config, determines mode, starts the analysis reader, starts filling
- `AudioBuffer.get_stream()` - Get processed audio with optional filters/resampling applied
- `AudioBuffer.get_raw_stream()` - Get unprocessed raw PCM audio (playback consumer)
- `AudioBuffer.read_chunk_for_analysis()` - Read one chunk for a passive analysis reader without mutating the buffer; raises when the chunk has been evicted (reader fell behind)
- `AudioBuffer.fill()` - Start filling from an async generator of PCM chunks
- `AudioBuffer.ready` - Event set when enough chunks are buffered past the seek point (threshold-based)
- `AudioBuffer.users` - The parties that wait for the buffer's audio or read it
- `AudioBuffer.source_duration` - The length the source reports for the whole item, with the fraction of a second it reports, known once its first audio is in. None for a source that reports no length, or one that ffmpeg only estimated from the bit rate
- `AudioBuffer.release_if_unneeded()` - Give up the audio and the source of a buffer that nobody reads and that left its queue's scope

### Buffer Lifecycle

```
1. _load_item() fetches stream details, creates buffer with wait_ready=True
2. Buffer starts filling from get_media_stream() in background
3. Analysis (loudness, smart fades) reads the same buffer in parallel, at lower priority
4. Player requests stream -> get_queue_item_stream() calls buffer.get_stream()
5. prepare_next_audio_buffer() pre-fills the item after the streamed one: 60s before the end of
   its stream, or for a realtime source once its audio has fully arrived
6. The queue's release_unneeded_audio() gives up every buffer that left its scope and that
   nothing reads
```

A player that moves on to another track by itself, after a skip on the speaker or a track it gave up
on, leaves the old track's buffer filling. On a provider with a stream limit that buffer holds the
slot the new track needs, so the single-item route cancels it once the player asks for another track
and no open request still streams the old one.

A buffer keeps track of its users. `get_buffer()` lists whoever only waits for the first audio,
`get_raw_stream()` every open read stream, and `get_queue_item_stream()` holds one `BufferUser` from
the moment it takes the buffer until it ends, so the wait for a source slot and the time before its
first read count as well. A stream also claims the queue item it decided to play, which holds the
item's buffer before the stream has it and when someone else creates it: the item stream for its
whole life, the flow stream from the moment it selects a track. The route that serves a single item
to a speaker claims it as well (`claim_item()`), from the moment it accepts the request until the
request ends: the item is held while the response is set up. A claim counts for the playback
session its stream is part of, and no longer once the queue the item is on plays in another session
or in none. The source of a buffer that still fills holds a stream slot of its provider, which lists
those buffers in `stream_slot_holders`. The slot is taken in the name of the buffer's queue, and a
source that delivers at playback pace can leave it reserved for that queue when it gives it back
(the player queues README says when). `release_if_unneeded()` gives up the audio and the source of
a buffer that no stream reads or holds to read and that left its queue's scope (the player queues
README says when that is), whether its source still fills or has delivered everything. It makes the
buffer invalid on the spot, so nobody takes it while its source unwinds, and a caller that only
waited for its first audio gets no buffer. It runs when a user of a buffer leaves, when a claim
ends, when the scope of its queue can have changed, and for every holder of a provider's slots when
a track needs one and none is free; when none of them gives way, a debug line names the holders,
their users and the streams that claim their items.

### Error Handling

- Producer errors are captured and surfaced when consumers try to read
- Consumers can drain remaining buffered data before the error surfaces at EOF
- Errors bubble up as `AudioError` through the streaming chain

## StreamsAudio

`StreamsAudio` is the audio processing sub-controller, initialized as `self.audio` on the StreamsController. It handles all audio-related logic that needs access to the MusicAssistant instance:

- **Stream acquisition**: `get_media_stream`, `get_stream_details`, radio/HTTP/file stream helpers
- **Queue streaming**: `get_queue_item_stream`, `get_queue_item_stream_with_smartfade`, `get_queue_flow_stream`
- **Format selection**: `get_output_format`, `select_pcm_format`, `select_flow_format`
- **DSP and output plans**: `get_player_output_plan`, `get_player_dsp_details`, `get_stream_dsp_details`
- **Crossfade management**: `crossfade_allowed`, `fade_into_pending`, `fade_pending`, `clear_crossfade_handover`

`AudioProcessingManager`, initialized as `self.audio_processing` on the
StreamsController, combines queue processing and per-player output plans into complete
`AudioProcessingChain` snapshots attached to `StreamDetails`.

## Stream Source Selection

A library track often has several copies: a local file, the same track on one or more streaming services, another account of the same service. `_get_stream_details` builds the candidates in `_get_streamdetail_candidates`: each available mapping is expanded to the instances that can serve it (the mapped instance, then the other accounts of the same streaming catalog) and narrowed to the music sources the playback user may use. Of a streaming service those are the accounts closest to the user (`helpers/provider_access.py`): their own, else the ones shared with them by name, else the ones shared with all. `rank_stream_sources` (`stream_sources.py`, pure, no provider calls) then orders them, and `_request_streamdetails` tries them in that order:

1. **The pin**: the copy the queue item's listing had for it (`QueueItem.origin`, see the player queues README) comes first, except in the `best_quality_per_track` mode. Audiobooks and podcast episodes keep their pin in every mode, so their progress stays on the account they were started from.
2. **Local first**: in the `prefer_local` mode, a non-streaming source (files, Plex, Subsonic, ...) before a streaming service.
3. **Own accounts**: the playback user's own music sources before shared ones.
4. **Quality**: the quality tier (unknown, low and high bit rate lossy, lossless, hi-res), then the mapping's quality score, which carries a small bonus for local and in-library copies.
5. **Mapped instance**: the instance a copy is mapped on before another account standing in for it.
6. **Ids**: the instance id, then the item id, so equal copies are tried in the same order at every selection and across restarts.

**Upgrade pass.** With `upgrade_below_quality` set, a first copy known to be below that tier gives way to every copy of a better tier: first the ones that reach the threshold, in the order above, then the others, the closer to the threshold the sooner. A copy of unknown format is not taken to be below the threshold, and its format is learned when it streams. It is the only setting that relaxes the pin, local first and the own-account preference; a source the playback user may not use never serves them. Audiobooks and podcast episodes are left out. When the first copy of a library track is still below the threshold after that pass, the other streaming services are searched for a match, at most once per queue item and within one `STREAM_SLOT_MATCH_TIMEOUT` for the whole search, and the candidates are ranked again. The search runs when an item's stream details are resolved, in practice the first time: for the item playback starts on that delays its start, for the items after it that is the next-track preparation, while the item before it plays. A reselection around a source at its stream limit does not search for a better copy. A match is stored as an unclaimed mapping, so a playback-time match never merges library items; a match of unknown quality is only stored, as it can not be judged against the threshold, and later plays learn its quality. A track no service has keeps the chosen copy, and a service without a match is not searched for that track again for a day (a `mass.cache` entry, which the stream-limit search honours as well).

Accounts set to step in when a closer one is busy are ranked apart and follow all other candidates, so they only serve a stream that none of those can.

An account can also be busy outside Music Assistant, playing on a phone or in a car. Right before a source opens, its provider is asked for a device the stream must not take the account from (`MusicProvider.playing_elsewhere`), and told whether another candidate can still play the item. A device it names makes the candidate busy, and the error names that device when nothing else can play. When every candidate is busy, the last try goes to the best one that plays elsewhere rather than to a wait for a held slot: told that nothing else is left, its provider may let the stream take the account over, which starts at once.

Every candidate carries a short reason ("pinned", "own account", "hi-res 96/24", "upgrade: lossless 44.1/16 over lossy 320 kbps", ...), logged at debug level as the stream source order. An album picks its one source at enqueue time with `select_container_source`, which ranks whole listings in a similar way (local first, own accounts, a listing with every track, then quality); see the player queues README.

## Streaming Pipeline

```
Music Provider -> get_media_stream() -> FFmpeg (decode to raw PCM)
    -> AudioBuffer (raw PCM storage, analysis providers read it here)
    -> buffer.get_stream() -> Optional: FFmpeg (volume normalization, limiter after a positive gain, speed, fade-in)
    -> Optional: Smart Fades (crossfade mixing between tracks)
    -> FFmpeg (encode to output format with player-specific DSP)
    -> HTTP Response / Direct PCM stream
```

### Stream Entry Points

1. **HTTP endpoints** (`serve_queue_item_stream`, `serve_queue_flow_stream`): Used by players that consume HTTP streams (Chromecast, DLNA, Sonos, etc.)
2. **Direct PCM** (`get_stream`): Used by player providers that consume raw PCM directly (AirPlay, Sendspin, etc.)

A stream is asked for under the id of a protocol (or a player), and `PlayersController.get_output_protocol` turns that id into the protocol that renders it: its output format, DSP and stream callbacks apply. That is the protocol of the id itself, unless that protocol has another one render its streams (`PlayerProtocol.resolve_output_protocol`): a sync group answers with the protocol of its current leader, and with itself while it has none.

### The Length of a Stream

An HTTP stream declares no `Content-Length`: it ends when its audio does. Two traits of a player's protocol change that, and neither is a user setting:

- A player that is built around files (`PlayerProtocol.fetches_files`: Sonos speakers, DLNA renderers, MusicCast devices and Cast devices) gets a track as a file with its real length, see below.
- A player that stops or loops the audio without a length (`PlayerProtocol.requires_content_length`: Bluesound, Samsung WAM and Yandex Station) gets one on every stream that is not a file. A single item declares an estimate from its duration (`get_content_length`). The flow stream, a live source and an item without a duration declare 12 hours of audio, and the stream of a universal group 4 GiB: a length they never reach. An announcement is rendered in full and sent with its real length.

### A Track as a File

A player that is built around files (`PlayerProtocol.fetches_files`) wants the length of a track up front, and pauses, resumes and seeks by asking for a part of the file. For such a player `serve_queue_item_stream` serves a track as a WAV or an MP3 file: a `Content-Length`, `Accept-Ranges: bytes`, and a `206` for a `Range` request. The flow stream is never a file. `StreamsController.serves_as_file` decides: a track with a known duration, WAV or MP3 as output codec (the two whose size is known before the audio is encoded), normal playback speed, no fade-in and no declared tail overlap, and no mix with its neighbours for a player that needs its files complete (see below). Everything else keeps the stream without a length.

- The file is virtual. Every request that needs audio gets an encode of its own, read from the track's `AudioBuffer` at the position that belongs to the byte offset, and that encode ends with its connection. Nothing goes to disk; only the first megabyte of a file is kept in memory, because players ask for the start again before they resume or seek.
- The same offset always gives the same audio. A player may put the bytes of different requests next to each other, so an encode starts a second or more before the part that is asked, and drops what comes before it: filters and resamplers have settled by then. It starts on a whole frame of every format the audio passes through, which for a WAV file is a whole second. What is left is dither, when a WAV file goes from more bits to 16.
- An MP3 file is frames of 1152 samples at 320 kbit/s and nothing else: no tag, no Xing header, and no bit reservoir (`-reservoir 0`), so no frame holds audio of another one. It has one frame more than its audio fills, and a frame is 144 x bit rate / sample rate bytes. At 44.1 kHz that is no whole number, and the encoder pads frames with a byte in a pattern that starts over every 49 frames (51200 bytes); `mp3_frame_offset` follows it. An encode starts on a frame where that pattern starts over and that is a whole frame of every sample rate the audio passes through (every 1.28 seconds at 44.1 kHz, every 0.12 seconds at 48 kHz), a second or more before the part, and the encoder gets its audio without dither. Its frames are then the very bytes of one encode of the whole file. The last 128 bytes, where a renderer looks for an ID3v1 tag before it plays or seeks, are answered with zeros without an encode, also for a renderer that asks for them at the end of a size the file had before its audio ended short of it.
- The declared length is exact when the track was decoded to its end before the first request. Else, when the source of the track reports its length to a fraction of a second (`AudioBuffer.source_duration`, which ffmpeg read from a header), that length is declared with `PRECISE_LENGTH_MARGIN` on top, for the little more audio a source decodes to. It is the length of the audio that plays. The duration of the item and the one its provider gives (the stream details) can be those of another version of the song, as with a library item that has several, so they only count when they say there is more: when one of them is longer than rounding the source's length explains (by more than half a second), or when the source reports no length, one in whole seconds, or was not opened yet when the first request comes, the longest of the three plus a second is declared. More audio than declared is cut off, and logged with how much it is.
- Audio that ends before the declared length ends the file in one of two ways. For most players the body just ends; from then on the file has its real size, and a request at or past it gets a `416` with that size. A player that takes that answer as an error instead of as the end of the track (`PlayerProtocol.requires_complete_files`: Cast devices) gets a file that keeps its declared size: the rest of the body is silence, and so is every later part at or past the end of the audio (`FileStream.audio_end`), which is answered without an encode. `FileStream.silence` makes it from the offsets alone, so the same offset keeps giving the same bytes: zeros in a WAV file, and in an MP3 file the frames it has there, each a header as the encoder writes it for a frame of silence and no audio data. It starts where the encode really ended, so the size is exact whatever a resampler rounds. Only a source that was read out for a player that stayed ends a file either way: an encode also ends when its audio is taken away, its player hangs up or the session is replaced, and then nothing is filled and no size is set. A file that misses more than `MAX_FILL_SECONDS` of audio is not filled either and ends as it does for every other player: its item lists far more than the audio that plays has (a preview of a track), and ending early costs the player no more than the audio it still holds. A file with a mix (below) ends early on purpose and is never filled, so `serves_as_file` gives such a player no file for a track that is mixed with its neighbours.
- Pacing stays with ffmpeg, as for every stream, and only audio the file never sent before counts against it. A file keeps the parts it handed to players, and sends audio it has not sent before no further ahead than its allowance: its head start (`FILE_HEAD_START`: 60 seconds, 12 for a source that hands its audio over just-in-time) plus 1.1 seconds for every second since its first request, counted as the length of all the distinct parts it sent. An encode gets at once the audio from where it starts up to where the stretch the file sent there ends, plus the credit of the file: what is left of its allowance, at most its head start. After that it runs at playback speed, so a tenth of a second of credit builds per second of listening. So a request that a player drops before it gets any audio costs nothing, a player that seeks back or takes over a group gets what was sent at once, any number of times, and a seek forward right after a start gets little. However a player asks for the parts of a file, it can never pull the file faster than (its length - its head start) / 1.1.
- One encode runs per file and address: a request for another part ends the one before it from the same address. A request from another address is another player (a speaker that leaves a group asks for its own part as it goes, and the new leader of a group asks a few seconds behind where the old one got) and runs beside it until that player hangs up, when its part starts in the stretch the running encodes read in: it gets audio that left before, and then runs along. A request for any other part takes the file over: it ends every encode that runs, and the encodes after it read in the stretch its part starts in. So audio that was not sent yet only leaves at the end of one stretch, within the allowance of the file, however many addresses ask. Behind a proxy every request has the same address. A player has three files at most, and they go when the queue stops.
- A file is kept under the id its url names. The protocol that id resolves to (`PlayersController.get_output_protocol`) renders each part and gets the callbacks; for a sync group that is the protocol of its leader now. So a group that changes its leader goes on with the same file: its formats stay those it was made with, and the parts after the change get the DSP of the new leader.
- A GET for a file the player asked for before, of the item the queue plays now, means the player resumed or seeked by itself: the stream calls `PlayerProtocol.on_file_requested_again`. A player that does not report its new position by itself (a DLNA renderer) reads its state back from the device then.

In a queue with crossfade or smart fades the stream of a track is more than the track: it starts with the end of the mix that the track before it began (the lead-in), and it ends with the first part of the mix into the track after it. `get_queue_item_stream_with_smartfade` makes those mixes once and live, as for every player. `MixedTrack` runs that stream as passes and keeps what the mixes yield, so a file can be cut from it:

- A pass that plays the track from its start takes the fade into it, which becomes the lead-in of the file. The track's own audio goes to the request that drives the pass, at the pace of that request. From the moment the track is read to its end the pass runs on by itself: the held tail and the mix are kept as the end of the file, and the rest of the mix goes to the next track as for any stream.
- A later request gets the lead-in and the end from memory, and the audio between them from the track's buffer. When the end has not been made yet it runs a pass of its own from its position (`start_ms`), which takes no fade into the track and stores no duration. A pass ends with its request, unless it is making a lead-in or an end.
- One pass runs at a time. While it runs for a player that is still there, a request of another player reads beside it: the track's own audio from the buffer, up to where a pass starts at the latest or as far as a pass has passed the track's own audio, and the end once it is kept. When that request gets further first, a pass that waits for no request takes the place of the running one: it reads the track on as its source delivers it and makes the end, and every request reads the track's own audio behind it from the buffer, the one that drove the pass as well. So no request waits for another player to read on, nor for a source that still delivers the track to have delivered all of it. A request that waits for a mix looks every half second whether its player is still there, and a pass that waits for no request makes no mix once every player has gone.
- The track's own audio is read from a whole number of seconds after the lead-in, one to two seconds before the audio that is asked: a whole frame in every format, so the same samples as in the pass from the start, and with the volume normalization that the fade into the track pinned it to. The tail that is held back for a fade is cut at exactly the fade window, so every pass starts the fade at the same moment. A pass never starts inside that tail: a request into the last seconds of a track reads the track from before it, so the mix is the one a playthrough makes. A source that still delivers the track has its audio passed on before the tail is held back, so a pass can have handed out audio of the tail. A pass after it then starts just before that audio, and the end starts after it: what a request got as the track's own audio stays that for every request.
- The file declares the track from its start to its end, and four seconds more with smart fades, which can slow the end of a track down. Once the fade into the track is known the size is what the fade left of the track, and once the end is made it is the real size. The body ends where the mix has taken over.
- Kept as PCM, for the track that plays and the one after it: the lead-in and the end, each at most the fade window (8 seconds by default, 45 with smart fades).
- A track that comes around again while its file is still kept (a queue that repeats one track, or two) would get the file of its play before, with those mixes in it. Such a queue keeps the stream without a length.

An item that declares a tail overlap keeps the stream without a length. The track it plays into is a file that starts with that mix.

## Audio Analysis

When a buffer starts from the beginning of an item (not for audio sources or sound effects), `audio_buffer.py` hands it to `AudioAnalysisController.start_analysis()`. Every audio analysis provider that is offered the session can accept it and reads the same retained PCM at low priority, so a track is analysed while it plays without a second fetch. Results are stored in `audio_analysis.db`.

A provider declares the media types it is offered in `media_types` (tracks only by default). `_start_analysis_on_providers()` offers a session, live or background, only to the providers that declared its media type.

A live source (`MediaType.AUDIO_SOURCE`) has no buffer. `get_audio_source_stream()` hands its audio to `AudioAnalysisController.start_source_analysis()`, which offers it only to providers that declared `AUDIO_SOURCE`, and only when the source allows it (`AudioSource.allow_audio_analysis`, set by the plugin for a live input such as a line-in, unless the user disabled it in the settings of that input; off for what a streaming service delivers to a receiver). With no such provider nothing is started and the stream copies no audio. The session runs in realtime while the stream does and the source its session holds allows it (a plugin whose setting changes hands the session the rebuilt source with `PlayerController.refresh_source()`): audio is fed in one-second blocks without ever waiting, dropped beyond `LIVE_SOURCE_BACKLOG_SECONDS` while a provider falls behind, and a failure of the analysis switches it off for the rest of the stream instead of failing the stream. One worker owns the session from the providers' start to the end of the stream, and releases all of it at whatever stage it ends. Nothing of it is stored: no result, no failure, no place in the background scan.

A radio station has one session, shared by every buffer that plays it: a later buffer of the station joins it, the reader goes on with another buffer when the one it reads ends, and skips ahead when it falls behind the played audio.

A provider can report what plays in a live source or on a radio station with `AudioAnalysisProvider.report_stream_metadata()`, which `AudioAnalysisController.show_stream_metadata()` hands to the session. It returns whether the report is accepted; on False the provider stops recognising for that session. Reported metadata is display only and never stored. A recogniser returns quickly from `process_pcm_chunk` and recognises in a throttled task of its own (one sample every 30 to 60 seconds).

- **Live source**: it is shown on the source's session (`PlayerController.show_analysis_metadata()`) while the owning plugin has reported nothing itself (`AudioSourceSession.stream_metadata_reported`), and only for the stream the analysis follows. It is withdrawn when the session ends or the reporting provider leaves it.
- **Radio station**: it is kept on the station's session, never in `StreamDetails`, so the station's own metadata keeps its provenance. A report becomes due once the listener reaches the audio it came from (the reader's lead over the playback position of the buffer it reads) and is then shown on every queue whose buffer is joined. `AudioAnalysisController.shown_stream_metadata()` gives what a stream shows: the station's own metadata, or else the recognised one. The player's current media, its artwork and the ICY title Music Assistant relays all read it. Once the station sends metadata of its own, that wins for the rest of the session and reports are refused. The recognised title is withdrawn when the session ends, the reporting provider leaves it, or the station sends its own metadata.

### Loudness Measurement
- Produced by the `loudness_analysis` provider (`providers/loudness_analysis/`): FFmpeg `ebur128` over up to 10 minutes of PCM
- Result stored for future volume normalization (avoids dynamic mode overhead)

### Smart Fades Analysis
- Produced by the `smart_fades` audio analysis provider (`providers/smart_fades/`), for music tracks only (`MediaType.TRACK`): live through `AudioAnalysisController.start_analysis()` while a track streams, and by the background scan for local files
- Stores the whole track's beats, downbeats, BPM, meter, key, RMS energy, four band RMS envelopes (`band_rms_*`) and FireRed vocal activity in `audio_analysis.db`; the provider's README describes the models
- The mixer reads both rows with `get_audio_analysis()` at `SMART_FADES_ANALYSIS_DOMAIN` priority

## Smart Fades

Smart fades mix the outgoing track's held-back tail (up to 45 seconds) with the incoming track's head in one ffmpeg process, in both flow mode (continuous stream) and per-item mode (gapless playback). A source that hands its audio over just-in-time (`StreamDetails.is_realtime`) holds that tail back out of what it banks ahead of playback, and the head start of the player comes out of the same bank: at the first track changes of a session on such a source there is less than the fade window left to hold back, or nothing, and the fade is shorter or left out. `SmartFadesMixer.build()` picks the fade for each boundary from the crossfade mode:

- `SMART_CROSSFADE`: `SmartCrossFade` plans the transition with `SmartCrossFadePlanner` and renders it with `TransitionRenderer`
- `STANDARD_CROSSFADE`: `StandardCrossFade`, a fixed-length overlap after stripping trailing silence
- `VOICE_OVER`: `VoiceOverFade`, a declared transition that plays as declared and is never planned

An item that declares a tail overlap (`StreamDetails.tail_overlap`) plays it as `VOICE_OVER` into the item it was planned against, whatever the queue's crossfade setting: on the flow stream, and per item on a player that plays gapless, where the incoming item's request takes the smart fade stream to pick the mix up. A plugin about to queue such items asks for the queue's boundaries to be mixed with `set_boundary_mix_required`; at each play start the controller then puts only a player whose selected output protocol cannot play gapless in flow mode.

A smart crossfade falls back to the standard crossfade when a track has no analysis row with BPM and beats, when the planner raises `SmartFadeNotApplicable` (the held-back tail falls silent within its first 8 seconds, or no candidate fits), or when the build fails.

### Planner Pipeline

The planner reads only the two `AudioAnalysisData` rows and the length of the held-back tail, never audio. `SmartCrossFadePlanner.plan()` runs:

1. `build_transition_context()` computes the frozen `TransitionContext`: the outgoing anchor (energy mix-out point, folded with the kick die-out and snapped to a downbeat) and audible end, the tier and what made it a quick fade, vocal masks, kick runs, mastered fade and coda zones, and the segue facts. A quiet but audible outro is anchored at its audible end and planned like any other tail.
2. The generators in `default_generators()` emit `CandidateSpec`s: bar ladders at several outgoing anchors and incoming entries, segue overlaps, filter outs and echo outs.
3. `CandidateFactory.build()` times each spec into a `Candidate`, a `TransitionPlan` (anchor, overlap, entry trim, tempo ramp) plus `PlanMetrics` (audible trim, vocal collision, kick clash), or drops it as infeasible.
4. `CandidateSelector` scores every candidate against every policy in `default_policies()` and picks the lowest total penalty among the survivors, under the style rules below. Every policy runs on every candidate, so the VERBOSE scoreboard is complete.
5. `PlanAssembler.finalize()` adds the EQ handover to the winner only.

`SmartCrossFade.build()` then hands the plan to `TransitionRenderer` for the filter chain and `CrossfadeTimingInfo`.

When every candidate is rejected, or no blend or cut survives, a rescue pass tries late-anchored rungs, a segue (also for a beatmatchable pair) and, for a pair that can't be beatmatched, the dressed styles. Without a winner there, `FallbackCrossfadeFactory` ships a plain 8 second equal-power fade, or `EmergencyHandoffFactory` a 0.4 to 1 second click-free handoff when the fallback's vocal collision exceeds twice the candidate limits.

### Transition Styles

The plan's `TransitionStyle` says how it is timed and rendered. `TransitionContext.preferred_style` is `BLEND` for a beatmatchable tier and `SEGUE` for every other pair, and `OverlapPreferencePolicy` penalizes the other styles.

- `BLEND`: the beatmatched blend, on tier `FULL_BLEND` or `TEMPO_BLEND`. A pair is beatmatchable with the same meter, a BPM gap of at most 6 % and at least 8 regular downbeats before the anchor; above a 3 % gap the incoming track must also open on its beat, with a kick in one of its first two bars. `FULL_BLEND` also needs compatible keys, RMS data and 4/4. 8 bars, 16 on a full blend between two near-instrumental decks, with a bass, mid and high EQ handover. The outgoing track ramps its tempo (rubberband, at most 6 %) before the overlap, over at least 10 seconds and at most about 0.3 % per second; `_drop_unneeded_stretch()` ships the blend unstretched when a deck has no kick in the overlap. A segue never replaces a surviving blend.
- `SEGUE`: an unsynced overlap where the outgoing track has gone quiet. The quiet tail runs from the last bar-smoothed point at or above -8 dB of the track's sustained level to the audible end, the quiet head from the incoming start to its first rise to that level. The overlap is their sum, capped at 15 seconds and the room, and shrinks in steps down to the cut's length (at least 2 seconds) for the clash checks to choose from; quiet material shorter than that gives no segue. Within the quiet material a side that is already quiet plays as recorded (`nofade`) and a loud side fades equal-power; a longer overlap fades both sides. A segue that fades both sides keeps the EQ handover. A segue replaces a cut only when it lasts at least as long.
- `FILTER_OUT`: 4 or 2 outgoing bars (2 across meters) under a high-pass that sweeps from 20 to 600 Hz along with the volume fade, so the outgoing kick drops out. It suits a pair in the same meter up to a 20 % BPM gap.
- `ECHO_OUT`: the outgoing dry signal stops on a downbeat, the beat before it repeats as four decaying taps at the outgoing tempo, and the incoming track starts at full level on its first downbeat. The mix runs through a -0.5 dB limiter. It suits a BPM gap above 20 % or a pair across meters.
- `CUT`: an unsynced volume fade without EQ: 4 bars up to a 12 % BPM gap, 2 bars up to 20 %, 1 bar beyond, at most 2 bars across meters.

A dressed style (`FILTER_OUT`, `ECHO_OUT`) replaces a winning cut whose kicks overlap for more than one beat, and wins on its own only in the rescue pass. The style that suits the gap (`TransitionContext.dressed_style`) wins when one survives, the other is the fallback.

### Clash Checks

Both checks only count what plays on both decks at once, so a voice or a kick on one side is never a clash.

- Vocals (`VocalCollisionPolicy`): rejects 2 seconds or more of overlapping vocals, or 0.35 seconds or more weighted by the fade's simultaneous gain (`4p(1-p)`), and penalizes less. It abstains when both decks read as singing throughout (`vocal_collision_reliable`), and such a pair gets no segue.
- Drums (`RhythmClashPolicy`): a bar carries a kick when its stored low band (20 to 120 Hz) reaches half the track's reference. It judges segues and dressed styles only, rejecting more than 2 bars of overlapping kicks, weighted the same way, and penalizing less. A blend beatmatches its kicks, and a clashing cut gives way to a dressed style at selection.

Within its steps, the clash checks decide how long a segue runs. A segue may also run up to 15 seconds over loud material when neither deck sings near the boundary (vocal data required on both) and at least one of them has almost no kick there (`_beatless_long_qualifies()`).

### Logging and Replay

With the streams setting `smart_fades_log_level` at DEBUG, the planner logs one `planned transition:` line per boundary: style, tier, quick fade trigger (meter, tempo, beat grid or intro), strategy, winning generator, bars, overlap, BPM gap, whether a blend stretches, and a reason for a segue (quiet tail and head, curves, which deck sings and kicks) or a dressed style (the kick clash of the cut it replaced). VERBOSE adds the context line and the full per-candidate scoreboard.

`scripts/smart_fades_replay.py` plans random track pairs from copies of a server's `audio_analysis.db` and `library.db` without playing anything, and writes `pairs.csv` and `summary.txt` (tiers, styles, overlap lengths, quick fade triggers, vocal and drum overlap, music style). To measure a planner change, run it on both sides with the same databases, seed and `--buffer`; `--code` loads `music_assistant` from another checkout. It reads analysis data and library metadata only, never audio.

```
python -m scripts.smart_fades_replay \
    --analysis-db ~/.musicassistant/audio_analysis.db \
    --library-db ~/.musicassistant/library.db \
    --n 3000 --seed 20261010 --buffer 45 --out /tmp/replay
```

## Audio Overlay

The audio overlay is a per-queue feature (configured via `player_queues/overlay`) that mixes a
looping sound effect — any `sound_effect` media item offered by a provider — into the queue's
audio stream:

- Mixing happens once per queue stream (ffmpeg `amix`, overlay looped via `-stream_loop -1`),
  so all (synced) players consuming the stream hear the identical mix.
- An active overlay forces flow mode: the overlay must play continuously across track
  boundaries, which is impossible with per-item stream requests. Radio is the exception —
  it always plays as a single long-lived stream and is wrapped per-request instead.
- The internal PCM format is upgraded to F32 (like crossfade/DSP) for clipping-free headroom.
- Failures degrade gracefully: when the overlay source can not be resolved, playback simply
  continues without overlay; when the overlay input dies mid-stream, ffmpeg keeps passing
  the main audio. Music playback is never interrupted by the overlay.
- Note: audio already sitting in a player's (pre)buffer is unaffected by overlay changes,
  which is why the queue controller restarts playback on an audible change. For the same
  reason a seek can momentarily shift the overlay position — acceptable for ambient content.

## Changing the DSP while a stream plays

A stream can run the player's DSP filters in a filter process of its own, the live stage, ahead
of the process that encodes the stream. A stream with the stage plays a DSP change without a
restart. Any other stream runs in one process as before, and a DSP change restarts it. The
player's room correction runs in that process too, ahead of the filters, and a change of what
it plays counts as a DSP change. A room correction session can replace it in memory by a
version it previews (`set_room_correction_preview`), and switch it and the DSP off for a test
signal (`set_dsp_bypass`).

A correction can push audio at full scale over full scale, measured up to +1.5 dBFS for a level
only version, +2.8 dBFS with the bass timing and +4.4 dBFS with the full timing corrected. So
the output plan puts a limiter right after the correction while the player's DSP is off, built
as a Safety Limiter filter at its defaults and listed as one in the DSP details. With the DSP
on it adds none, the chain after the correction is the user's own. Every version of a preview
follows the same rule, also the one without correction. The limiter of volume normalization
sits ahead of the correction and follows its own rule: it stays while the player's DSP is off,
so such a stream has both.

Which stream gets the stage:

- A stream that starts within 5 minutes of the last time a user saved the player's DSP
  (`config/players/dsp/save` or `config/players/dsp/apply_preset`) or set its room correction
  (`room_correction/set`). So the first save restarts playback once, the stream that replaces it
  gets the stage, and later saves are seamless.
- It keeps the stage until it ends, also when the 5 minutes are over. A stream that starts
  after them runs in one process again.
- A DSP change that is no save, as after a group change or a removed impulse response, starts
  no such 5 minutes.
- A stream that starts while a room correction session holds the player's DSP live
  (`hold_dsp_live`): from its start or its last command until it is saved, ends or closes as
  idle. A hold counts as those 5 minutes do, for a Sendspin session too.
- A stream whose output plan plays the player's loudness (see
  [DSP loudness filter](#dsp-loudness-filter)), also without a save. A group that cannot run
  DSP plays no loudness, so its stream gets no stage for it.
- A Sendspin session that starts within those 5 minutes for one of its members. Each member
  that runs filters gets a filter process of its own, so only the member whose DSP changed
  switches, and the other members play on untouched. The session buffers about 2 s ahead
  instead of 30 s while those 5 minutes last for one of its members. Once they are over for
  all of them it buffers 30 s ahead again until it ends, and restarts once on a change, as a
  session that started with the long buffer does.
- A Sendspin member whose output plan plays loudness, also one that joins a running session.
  Its filter process can switch, but loudness never makes the session buffer less. In a
  session that buffers 30 s ahead, a DSP save still restarts playback once, and only a volume
  step of the loudness is handed over.
- Never: a mono stream, a live source with integer PCM, a track for a player that needs the
  gapless burst, and a provider that builds its own stream from the DSP filters (AirPlay,
  Snapcast, universal groups, MSX).

What a change does on a stream with the stage:

- The server starts a second filter process with the new chain, feeds it the last second of
  input again and every chunk after that, and once it has caught up crossfades to it over
  20 ms from one exact sample on, then closes the old process. The stream keeps its exact
  length.
- A filter that reaches further back than that second, such as a long impulse response, starts
  without the tail of the audio from before the change.
- While the new process catches up, the stream holds its output back once, for at most half a
  second, so that the new process also catches up on audio that arrives as it plays, such as
  radio.
- While nothing reads the stream (a paused player, or a next track that waits for the track
  before it to play out), the change waits and takes effect at the next read. When the new
  process has still not caught up 3 s after the stream is read again, the stream keeps its old
  filters until the next change or the next stream.
- A change is heard once the audio the player holds ahead has played, about 10 s on HTTP
  players and about 2 s on Sendspin.

Playback restarts instead:

- on a stream without the stage, and after a group change
- when the output channels change
- when a DSP change switches off the DSP that a track's volume normalization left its limiting
  to
- when the new chain has put out no audio after 5 s, or has not caught up with a stream that is
  read 3 s after its first audio. On audio that arrives as it plays, that is a chain that holds
  the audio back over half a second longer than the one that plays.
- when no stream of the player is open: the current track was handed over in full and the next
  one is not fetched yet, or it is the last track

How restarts for a DSP change behave:

- A DSP change within 3 s of a restart for a DSP change restarts nothing. Once the 3 s are
  over the newest change is handed over, or restarts playback once unless the stream that
  restart started already read it.
- While the restarted player does not report playing yet, for at most 30 s, a change waits the
  same way.
- A restart never starts a player again that was stopped or paused meanwhile.

When a changed DSP config is heard:

- The newest stored DSP config of a player is followed by one `PLAYER_DSP_APPLIED` for that
  player: after a save, after a removed preset or impulse response changed the config of the
  player, and after a change of the room correction it plays, which publishes the unchanged
  config again. Its data is the seconds (float) from the event until the listener hears the
  stored config. A config that a newer one replaced before its event was sent gets none, and
  so does the config of a player that was removed.
- A client shows a change as pending from its own save, or from the
  `PLAYER_DSP_CONFIG_UPDATED` of someone else's, until the applied event has arrived and its
  seconds have passed. The event can arrive before the result of the save command, so an
  event that arrives while the client's own save for that player still waits counts for that
  save.
- A stream that takes the change tells when its player plays the frame the new chain plays
  from, which `FilterHandover.hand_over()` returns, also for a chain that plays already.
  - A stream served over HTTP places that frame by the position the protocol it is served to
    reports: the frame lies as far ahead as its seconds from the start of the stream exceed
    that position. The stream of the item after the playing one adds the length of the
    playing item's stream, known once that item was handed over in full.
  - A Sendspin session places it by the time at which the commit with that frame plays, and
    tells no time when that commit does not come within the time a handover gets to land.
- The earliest time a stream tells counts. A stream that cannot tell leaves it to the others:
  a paused player, one that reported no position yet. When none can tell, the change counts
  as heard now.
- A restart counts as heard when its play command returned. A change made within
  `DSP_RESTART_SETTLE_SECONDS` after a restart counts as heard once the restarted stream is
  found to have read it, and else when the handover or the restart that follows tells.
- The event comes no later than `DSP_APPLIED_TIMEOUT_SECONDS` after the config was stored,
  then with 0. A config that changes nothing of what plays sends it with 0 at once. On a
  paused stream that takes the change, that lasts about a second.
- After a restart the event comes before the player has started the new stream, so the
  change is heard later than told by the time the player takes to start.
- A stream of a queue item tells no time once the session handed another stream of that item
  over in full, as with repeat one, since the position does not tell which of the two plays.

Pacing: a flow stream and a radio stream with the stage are paced by the encoding process as
any other stream. A single buffered track with the stage is paced by the server between the two
processes, at the same pace, and its pace starts when the track before it has played out.

## DSP loudness filter

The player's DSP config holds loudness as one filter of its list (`type: "loudness"` with
`reference_volume`), at most one. It plays at its place in the list, and only while the DSP
switch is on.

- It adds bass as the player's volume drops below the reference volume: a first-order low shelf
  with its half-gain point at 170 Hz (FFmpeg's `bass` with `p=1`, whose frequency is that point)
  and a constant cut of every frequency by 8 dB, the largest boost, so the stream never rises
  above full scale and the volume changes the level as it does without loudness. The boost is 0
  at and above the reference and grows by 0.4 dB per dB of volume below it, up to +8 dB at
  20 dB below. There is no treble boost.
- The volume turns into dB by 33 dB per tenfold volume, which makes half the slider 10 dB
  quieter.
- A save after which loudness plays (the DSP and its loudness filter on) and that has no
  reference volume stores one: the player's volume limited to 20 to 70. Without a stored one
  it plays at 40. A preset without a reference volume plays the player's own and stays
  selected whatever it is.
- Each player's loudness follows its own volume, also as a member of a group that runs DSP per
  player, and never the group volume. A group that cannot run DSP plays none.
- The output details of a stream list the loudness filter with `bass_db`, the boost it plays,
  and such an output is never reported bit perfect.
- The output details of a stream show a changed DSP config or a new boost once that stream
  plays it, so a save that a stream cannot take shows the old chain until the restart.

How it follows the volume:

- Loudness never makes a player's DSP live. A stream whose plan plays it gets the stage, which
  costs one more ffmpeg process per stream of the player, and a Sendspin member a filter
  process that can switch.
- Once a player's volume has held for 0.4 s and the boost changed by at least 0.5 dB, its
  playing streams hand over to the new boost as a DSP change does, a Sendspin group only for
  that member, also while the group buffers 30 s ahead.
- The new boost is heard once the audio the player holds ahead has played: about 10 s on HTTP
  players, and on a Sendspin group the audio the group has buffered, up to 30 s, about 2 s
  shortly after a DSP save.
- A volume change stores no config, so it sends no `PLAYER_DSP_CONFIG_UPDATED` and no
  `PLAYER_DSP_APPLIED`.
- A volume change never restarts playback. When no stream takes the new boost, the next stream
  plays it. A stream that started before loudness was switched on has no stage, and switching
  it on is a save, which restarts playback as a first save does.
- AirPlay, Snapcast, universal groups and MSX build their own stream from the DSP filters and
  take no handover, so there the boost follows the volume at the next stream, as after a play,
  a skip or a seek.

## Stream Types

| Type | AudioBuffer | Description |
|------|-------------|-------------|
| Queue tracks | Yes (SEEKABLE) | Regular track playback with full buffering |
| Radio streams | Yes (ROLLING) | Short rolling buffer, non-seekable |
| Announcements | No (own in-memory render) | Short one-off audio (TTS), rendered once and shared by all consumers |
| Plugin sources | No | Real-time audio (microphone, aux), streamed directly |

## Configuration

Key configuration entries (in streams controller config):

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `buffer_size` | String | Memory-dependent (`maximum` >=8GB, `balanced` >=4GB, `minimal` <4GB) | Audio buffer size preset |
| `volume_normalization_radio` | String | `fallback_dynamic` | Normalization mode for radio |
| `volume_normalization_tracks` | String | `fallback_dynamic` | Normalization mode for tracks |
| `allow_crossfade_same_album` | Boolean | `false` | Whether to crossfade consecutive album tracks |
| `stream_source_mode` | String | `best_quality` | Which copy plays when a track has several: `best_quality`, `prefer_local` or `best_quality_per_track` |
| `upgrade_below_quality` | String | `off` | A chosen copy below this quality (`lossy_high`, `lossless`, `hires`) gives way to a better one |
