# Streams Controller Architecture

This document provides an overview of the Music Assistant Streams Controller architecture, including audio buffering, streaming pipeline, and smart fades.

## Table of Contents

- [Overview](#overview)
- [Network Architecture](#network-architecture)
- [Inbound Audio](#inbound-audio)
- [Core Components](#core-components)
- [AudioBuffer](#audiobuffer)
- [StreamsAudio](#streamsaudio)
- [Radio Stations](#radio-stations)
- [Live Sources](#live-sources)
- [Stream Source Selection](#stream-source-selection)
- [Streaming Pipeline](#streaming-pipeline)
  - [Stream Entry Points](#stream-entry-points)
  - [A Request for a Queue Stream](#a-request-for-a-queue-stream)
  - [Titles in the Stream](#titles-in-the-stream)
  - [The Length of a Stream](#the-length-of-a-stream)
  - [A Track as a File](#a-track-as-a-file)
  - [A Track as HLS](#a-track-as-hls)
  - [Audio Passthrough](#audio-passthrough)
  - [A Stream without a Length as HLS](#a-stream-without-a-length-as-hls)
  - [A Stream Asked for as a Part of a File](#a-stream-asked-for-as-a-part-of-a-file)
  - [An Item outside a Queue](#an-item-outside-a-queue)
  - [Pacing](#pacing)
- [Audio Analysis](#audio-analysis)
- [Smart Fades](#smart-fades)
- [Audio Overlay](#audio-overlay)
- [Multi-channel Streams](#multi-channel-streams)
- [Changing the DSP while a stream plays](#changing-the-dsp-while-a-stream-plays)
- [DSP loudness filter](#dsp-loudness-filter)
- [Stream Types](#stream-types)
- [Configuration](#configuration)

## Overview

The Streams Controller is a core controller that manages all audio streaming to players. It provides:
- HTTP streaming endpoints for players on the local network
- Audio buffering with configurable memory usage
- Volume normalization (Automatic, measurement-based, and fixed gain)
- Smart crossfading between tracks
- Flow mode for continuous queue playback
- Audio overlay: a sound effect (e.g. rain) mixed into queue playback
- Announcement and live source streaming
- Ahead-of-time audio analysis (loudness, smart fades) by analysis providers, on the audio in the buffer
- What a visualizer draws of the audio a player plays (see [Visualizer Data](visualizer/README.md))
- Guards of the usage policy: every stream of provider audio to a player paced to about playback speed, a limit on the streams a provider runs at once, background analysis of local files only, and no audio for a provider that reads the playback buffer or a community provider that asks another provider directly (see [Filling and Reading](#filling-and-reading), [Pacing](#pacing), [Audio Analysis](#audio-analysis) and [An Item outside a Queue](#an-item-outside-a-queue))

## Network Architecture

The streams controller runs its own dedicated HTTP-only webserver on a separate port (default 8097), independent of the main webserver/API. This design is intentional:

- **No SSL/TLS**: Many audio players (especially embedded devices) have limited resources and struggle with SSL handshakes. Since the stream server only runs on the internal network, encryption is unnecessary.
- **No authentication**: Players need to access streams without credentials. Instead, the stream URLs of a queue, a live source and a live announcement include a **session ID** that is validated on each request to prevent stale or invalid stream attempts. An announcement URL names only its player, and is answered only while an announcement waits for that player.
- **Separate port**: Keeps audio streaming isolated from the API, allowing independent scaling and configuration.
- **The network of the players**: this controller is the one place that knows which network(s) the players are on, so other code asks it instead of having a network setting of its own. `get_source_ip()` gives the address of this host to bind for one device, `get_source_ips()` one address per network for a search or a multicast sender. Both follow the `bind_ip` setting, which users see as "Network of your players and devices" and which the mDNS search for players follows too. Without a picked network every local network counts, and the virtual interfaces of containers, VMs and VPNs are left out unless the user chose all networks (`use_all_networks`). A provider that holds on to such an address sets `reload_on_streams_network_change`, so it is reloaded when the network changes. `get_announce_ips()` is for the other direction: announcing this server to apps, such as a Plex app that looks for players. It gives one address per local network, whichever network is picked for the players, because the apps can be on another one. A search for players uses `get_source_ips()`.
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
  delivery.py          - ItemDelivery: how a queue item goes out to a player (a file, an HLS stream with its length, or a stream without one) and in which codec, settled once per playback session
  queue_stream_requests.py - QueueStreamRequests: the open requests for the streams of a queue and what they ended or served to their end, the restart of a stream a player lost, and the hold on a finished stream until the player played it out
  audio.py             - StreamsAudio: the stream details, buffer and decoded source of a queue item, the queue streams with their crossfades, volume normalization, and the output format and DSP of a player
  source_length.py     - The length an item's audio goes by, and whether a finished stream delivered all of it
  audio_processing.py  - AudioProcessingManager: processing details (normalization, DSP, output quality) reported to clients
  stream_sources.py    - Ranking of the copies of a media item (local file, streaming accounts) in the order they are tried
  source_selection.py  - SourceSelection: the copies a stream may play, the search for a copy on other services, and the request of its stream details
  audio_buffer.py      - AudioBuffer: in-memory PCM audio buffering with seek support
  file_stream.py       - FileStream: a track as a WAV or MP3 file with a declared length, for players that fetch files
  hls_stream.py        - HlsStream: a track as an HLS stream with its length, FLAC or Dolby Digital Plus segments in fragmented MP4
  passthrough.py       - PassthroughFiles: the local files that can be passed through to a player (Dolby Atmos), and the copy of their compressed frames
  live_hls_stream.py   - LiveHlsStream: a stream without a length as a live HLS stream
  declared_length.py   - the size a stream without a length declares to a player that needs one, and StreamPart: such a stream as the answer to a request for a part of a file
  live_sources.py      - LiveSources: a live source that plays on a player, as the stream (or live HLS stream) a player fetches and as raw PCM, each stream of it opened as an AudioSourceStream that selects it on its plugin
  mixed_track.py       - MixedTrack: the stream of a track with the mixes it starts and ends with, kept so a file can be cut from it
  kept_streams.py      - KeptStreams: the files, HLS and live HLS streams players fetch in parts, a few per player between their requests
  item_claims.py       - ItemClaims: the queue items streams decided to play, held for the playback session of the stream that claims them
  item_gain.py         - ItemGain, GainStage, ItemGains: the gain an item plays at with Automatic volume normalization when it has no loudness value of its own, and the stage that applies it
  audio_analysis.py    - AudioAnalysisController: analysis storage (audio_analysis.db) and scheduling
  audio_analysis_codec.py - Packed on-disk format of an analysis record (JSON header plus binary array payload)
  audio_analysis_database.py - AudioAnalysisDatabaseMixin: connection, schema version and quarantine of audio_analysis.db
  analysis_link.py     - AnalysisLink, PairRequest: the encrypted link between the server and an analysis worker and the request to be paired, each with both of its ends
  analysis_workers.py  - AnalysisWorkerPool, WorkerConnection: the paired analysis workers, their open links and the server end of the session of a track on one
  analysis_pairing.py  - PairRequests: the pair requests of analysis workers that wait for an approval
  analysis_worker_settings.py - the lines of the analysis workers in the settings of the streams controller: pair requests and paired workers
  analysis_worker_mode.py - AnalysisWorker: what a Music Assistant runs as an analysis worker, which loads the providers, keeps the links open and runs the session of each
  analysis_worker_servers.py - ServerFinder, server_at: the servers an analysis worker finds on its network, and the check that an address is a server
  analysis_worker_page.py - AnalysisWorkerPage: the page an analysis worker serves, on which it is paired with a server
  announcements.py     - AnnouncementRenderer: renders an announcement (chime + clip) once in memory for all its readers
  live_announcements.py - LiveAnnouncementManager: inbound WebSocket for spoken audio, played as an announcement
  constants.py         - Shared constants: buffer sizes, the pacing of streams to players (`PacingProfile`, head starts, `output_pacing_args`), timeouts and config keys
  errors.py            - Error types raised while acquiring a stream (RadioStreamRefusedError), and the cause of an error that a log line reports (root_cause)
  radio.py             - RadioStreams: the stream a radio url points to, its ICY, legacy Shoutcast and chained Ogg streams with the titles they carry, and the start and titles of an HLS station
  ogg_handler.py       - Chained OGG stream stitching for radio
  inband_titles.py     - Hands the title in a radio stream to its provider once it is heard
  smart_fades/         - Smart crossfade planning and mixing
    mixer.py           - SmartFadesMixer: loads both analysis rows, picks the fade, runs the mix
    fades.py           - SmartCrossFade, StandardCrossFade, FittedCrossFade and VoiceOverFade: the ffmpeg mix per mode
    fitting.py         - fit_crossfade: where a FittedCrossFade goes, from the audio of both tracks
    ending.py          - EndingFade: starts the next track where the outgoing one drops, from the audio itself
    levels.py          - How loud a part of a track is over time, for the fades that listen to the audio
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
  visualizer/          - VisualizerSource and VisualizerRelay: what a visualizer draws of the audio a player plays, with a README of its own
```

Supporting modules in `helpers/`:
- `helpers/audio.py` - Generic audio utilities (PCM helpers, format conversions, silence stripping)
- `helpers/ffmpeg.py` - FFmpeg process management
- `helpers/processor_budget.py` - Holds the background analysis to an average number of processor cores

## AudioBuffer

`AudioBuffer` is the primary interface for all buffered audio streaming. It stores **raw decoded PCM audio** (no filters applied) and serves as the single source of truth for audio data.

### Design Principles

1. **Always-on buffering**: Every queue stream (tracks and radio) goes through an AudioBuffer
2. **Raw PCM only**: The buffer stores decoded audio in original sample rate and bit depth. Filters (volume normalization, playback speed, etc.) are applied when reading via `get_stream()`
3. **Pre-initialization**: Buffers are created and start filling before the player requests the stream, ensuring immediate playback start
4. **Buffer reuse**: Existing valid buffers are reused for seek operations and reconnections
5. **Smart seeking**: Forward seeks within 20 seconds of buffered data wait for the producer, except on a realtime source, which never waits. A seek further ahead, or back before the played audio the buffer keeps, starts a new producer: at the seek position for a realtime source, past the first minute, or where the buffer can not hold the audio up to it; else from the start of the item

### Buffer Modes

- **SEEKABLE** (tracks): Maintains a deque of 1-second PCM chunks with seek support. Old chunks are discarded when the buffer reaches max size, keeping a fifth of the window, at most 60 seconds (`PLAYED_AUDIO_RETENTION`), of played audio for skipping back: 12 seconds on Minimal, 60 on Balanced and Maximum
- **ROLLING** (radio/non-seekable): Short FIFO buffer (~15 seconds) where the consumer pops chunks sequentially. A radio station has no start: a request for any position joins its buffer where it is, while its source runs and no other request reads it, so a player that asks twice at the start (a Sonos does) gets one stream of the station. A new reader first gets the last seconds the reader before it took, as many as the station buffers before it starts: that player drops what its first request read, so its second one would start without a reserve otherwise. A request that would share the buffer with another reader gets a buffer of its own, as each chunk goes to one reader only. An item that can not seek but has a start gets a new buffer when asked for audio that was already read

### Filling and Reading

Nothing creates a buffer directly. `AudioBuffer.get_buffer()` returns the buffer the stream details already hold when it can serve the asked position, and makes a new one otherwise: it reads the buffer size setting, picks the mode, probes the source format when it is not known, hands the buffer to the [audio analysis](#audio-analysis) when the item and the start position call for it, and starts filling it from `get_media_stream()`. A caller that asks to wait gets the buffer once its `ready` event is set. That happens when enough audio past the seek point is buffered, but also when the source ends, fails or the buffer gives its audio up, so the wait checks for those before it returns. For a realtime source enough is one second, as every second asked for is a second of delay. A radio station needs two: one that sends no burst at its start fills one chunk per second, so a player that starts on a single chunk runs dry before the next one is in. The first item of a playback session on a realtime source that allows a single stream banks `REALTIME_COLD_START_BANK` seconds when it has less than `REALTIME_COLD_START_MAX_REMAINING` seconds left: the next item can only start once it ended, and without a lead a player can drop out in the silence that restart leaves (a Sonos Era 100 does).

Playback reads through `get_stream()`. It hands out the buffered chunks as they are, and runs them through ffmpeg only when filters apply or another PCM format is asked for. Underneath it, `get_raw_stream()` reads the stored PCM from the seek position on and applies the gain of volume normalization when it is given a gain stage.

Analysis and the visualizer read through `read_chunk_for_analysis()`, which leaves the buffer as it is: it discards nothing, does not make room for the source and does not count as activity, so they never change what playback gets. A reader that falls behind the played audio the buffer keeps gets `AudioBufferDiscarded` instead of its chunk. A radio station still serves the last seconds it handed out, those it keeps for a player that asks twice.

The audio of a buffer is for the server itself: these three functions refuse a call from the code of a provider, by the module that makes the call. A provider that moves along with the music gets what it draws from the [visualizer source](visualizer/README.md), and one that analyzes it is handed the audio as an [audio analysis](#audio-analysis) provider.

Once its source is opened, a buffer also knows the length of the item: `source_duration` is the length of the whole item when it can be trusted (see [The Length of a Source](#the-length-of-a-source)), and `source_length_read` says whether ffmpeg read a length from the source at all, an estimate included. Who uses a buffer and when it gives its audio and its source up is described in [Buffer Lifecycle](#buffer-lifecycle).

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
and no open request still streams the old one. A track whose buffer still holds its audio from
where its stream starts (`AudioBuffer.is_playable`, nothing dropped yet) needs no slot, so a request
for it cancels nothing: a new leader of a group asks again for the track that plays now after the old
leader fetched the next one.

- **Users**: a buffer keeps track of its users (`BufferUser`). `get_buffer()` lists whoever only waits for the first audio, `get_raw_stream()` every open read stream (a speaker's request, a direct PCM consumer, the flow stream and the fade-in it collects ahead of time, a fade into the next track), and `get_queue_item_stream()` holds one user from the moment it takes the buffer until it ends, so the wait for a source slot and the time before its first read count as well.
- **Claims**: a stream also claims the queue item it decided to play (`ItemClaims`). The claim is on the item, so it holds whichever buffer the item has or gets, also before the stream has it and when someone else creates it: the item stream for its whole life, the flow stream from the moment it selects a track. The route that serves a single item to a speaker claims it as well (`claim_item()`), from the moment it accepts the request until the request ends, so a queue change while the response is set up leaves the track the speaker asked for alone. Every stream takes its own claim away when it ends. A claim counts for the playback session its stream is part of, and no longer once the queue the item is on plays in another session or in none.
- **Stream slots**: the source of a buffer that still fills holds a stream slot of its provider, which lists those buffers in `stream_slot_holders`. The slot is taken in the name of the buffer's queue, and a source that delivers at playback pace can leave it reserved for that queue when it gives it back (the player queues README says when).
- **Release**: `release_if_unneeded()` gives up the audio and the source of a buffer that no stream reads or holds to read and that left its queue's scope (see [Look-Ahead and Buffering](../player_queues/README.md#look-ahead-and-buffering) in the player queues README), whether its source still fills or has delivered everything. It makes the buffer invalid on the spot, so nobody takes it while its source unwinds, and a caller that only waited for its first audio gets no buffer. It runs when a user of a buffer leaves, when a claim ends, when the scope of its queue can have changed, and for every holder of a provider's slots when a track needs one and none is free; when none of them gives way, a debug line names the holders, their users and the streams that claim their items.

### Error Handling

- Producer errors are captured and surfaced when consumers try to read
- Consumers can drain remaining buffered data before the error surfaces at EOF
- Errors bubble up as `AudioError` through the streaming chain

## StreamsAudio

`StreamsAudio` is the audio processing sub-controller, initialized as `self.audio` on the StreamsController. It holds the audio logic that needs the MusicAssistant instance (providers, queues, config); generic audio helpers that do not need it live in `helpers/audio.py`. The routes of the StreamsController, the player queues and several player providers reach the audio of a queue item through it.

A queue item becomes audio in three steps. `get_stream_details()` resolves the item to the stream details of one copy and stores them on the queue item. It runs just in time, as stream details expire. The choice of that copy is made by `SourceSelection` (`source_selection.py`, see [Stream Source Selection](#stream-source-selection)), and the stream a radio url points to is resolved by `RadioStreams` (`radio.py`). `get_audio_buffer()` then returns a ready buffer for the item. It serves one call per queue item at a time, so concurrent callers share one source, and when the provider has no free stream slot it picks another copy, stops a source that nothing needs, makes a queue that is paused or plays the account for someone else give its slot up, or finds a copy on another service. When none of that frees a slot and the account's take-over setting is on, a play command stops the other player that holds it, when the user may control that player. Last, `get_media_stream()` decodes the source to the PCM the buffer stores, from a provider stream, a local or multi-part file, an HTTP or HLS url or a radio station (see [Radio Stations](#radio-stations)). A live audio source skips the buffer: `get_audio_source_stream()` hands its audio on as it arrives, no faster than it plays, and through ffmpeg only when the format differs (see [Live Sources](#live-sources)).

The stream a player gets is one of three. `get_queue_item_stream()` plays one item from its buffer, with volume normalization and the other filters applied as it is read. `get_queue_item_stream_with_smartfade()` plays one item with a crossfade into the next. `get_queue_flow_stream()` plays all items on one stream, which ends before a radio station. `get_overlay_mixed_stream()` mixes the queue's audio overlay into the stream that plays it.

Each stream is built in one PCM format. A single item gets the highest rate the player supports up to the source rate, so the source is never upsampled, and the source bit depth unless crossfade, the audio overlay, volume normalization or DSP is active, which need 32-bit float headroom (`select_pcm_format()`). It also gets 32-bit float when it can get the live DSP stage while the player's DSP was saved within the last 5 minutes, even with DSP switched off, as the stage works in float (see [Changing the DSP while a stream plays](#changing-the-dsp-while-a-stream-plays)). The one format of a flow stream is described in [Stream Entry Points](#stream-entry-points). What the player receives, and the filters that get it there, come from `get_output_format()`, `item_output_format()` and `get_player_output_plan()`; player providers that build their own streams use these as well.

A crossfade between item streams spans two requests of the player. The stream of the outgoing item mixes the fade and hands the rest of the mix to the stream of the next item (`CrossfadeHandover`). A speaker can ask for the next item before the outgoing stream has finished that mix, so the stream routes and a player provider can ask whether a fade into an item is still being built or waits to be played (`fade_into_pending()`, `fade_pending()`); such a fade only plays through `get_queue_item_stream_with_smartfade()`. `crossfade_allowed()` decides whether an item may be mixed into the next at all, and the queue drops a pending fade with `clear_crossfade_handover()` when it starts over or stops.

The claims of the streams on the queue items they decided to play (see [Buffer Lifecycle](#buffer-lifecycle)) are kept by `ItemClaims` (`item_claims.py`); `StreamsAudio` passes `claim_item()`, `item_claimed()` and `claimed_items()` on to it, as it passes the player queues' questions about which providers can stream an item on to `SourceSelection`.

`AudioProcessingManager`, initialized as `self.audio_processing` on the StreamsController, combines queue processing and per-player output plans into complete `AudioProcessingChain` snapshots attached to `StreamDetails`.

## Radio Stations

`RadioStreams` (`radio.py`) reads radio stations. `resolve_radio_stream()` unwraps the playlist a station url can point to and takes the stream type from the headers of the stream: ICY, legacy Shoutcast, chained Ogg (`IN_BAND`), HLS or plain HTTP. What it finds is cached per url for three hours, but not after a connection error.

- **Who reads it**: `RadioStreams` reads an ICY and a Shoutcast stream itself, with the titles in them, and `ogg_handler.py` reads a chained Ogg stream through its plain reader (`get_reconnecting_radio_stream()`). ffmpeg reads an HLS and a plain HTTP station itself.
- **Reconnects**: an ICY stream and the plain reader reconnect when the connection drops, and give up after a run of reconnects without audio. A Shoutcast stream does not reconnect. The urls of a station with several are mirrors, tried in turn (`get_reconnecting_icy_radio_stream()`). ffmpeg reconnects a plain HTTP stream, and fetches a failed HLS segment again (`HLS_RADIO_SEGMENT_RETRIES`).
- **Restarts**: signed urls expire, so a station that played and then fails starts again on fresh stream details from its provider, a second later (`_get_restarting_radio_media_stream`). It gives up after `RADIO_MAX_FAILED_RESTARTS` restarts in a row whose runs were shorter than `RADIO_RESTART_MIN_PLAYTIME` seconds, so its provider is not hammered.
- **An HLS station**: `RadioStreams` picks the variant (`get_hls_radio_source()`) and where the stream starts: `HLS_RADIO_LIVE_START_SECONDS` behind the live edge, at least `HLS_RADIO_MIN_START_SEGMENTS` segments (`get_hls_radio_start()`), which leaves room for the burst. ffmpeg reads it at playback speed after a burst of `HLS_RADIO_INPUT_BURST` seconds, and makes up the time a slow segment cost at `HLS_RADIO_INPUT_CATCHUP` times that speed, so a slow segment does not starve the player, and loops the playlist, as such a station can otherwise stop after some minutes. When its provider sets no metadata callback of its own, the title is read from the playlist every 5 seconds, from the entry as far back as the stream started (`_update_hls_radio_metadata`), so it is the title of what plays. When the playlist of the picked variant answers 404, the station plays a backup it lists with equal attributes. Every start and restart tries the first one again.

### The Title in a Radio Stream

A radio provider that shows what plays itself sets a metadata callback and
`STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY` in the data of its `StreamDetails`. The title the
stream carries (ICY or chained Ogg) then goes to `STREAMDETAILS_INBAND_TITLE_KEY` instead of
the stream metadata, for the callback to read. The reader is ahead of the listener: a
station can send many seconds of audio at once when the stream opens, and the buffers of
the server and the player add more. So `inband_titles.py` keeps a title with the second of
the stream it was read at, and the playback tracker hands it over once the queue plays that
second, and calls the callback at once. That position counts from the start of the stream: a
Sonos speaker starts its own count at 0 again at every new title in the stream, and its
provider adds what it played before. A stream played again gets a new buffer, and a title
still waiting for a second of the earlier one is dropped; a station that restarts on fresh
stream details goes on filling its buffer and keeps its titles. A title waits at most a
minute, and one read without a buffer is handed over at once.

## Live Sources

A live source (`MediaType.AUDIO_SOURCE`) is audio a plugin delivers as it happens, such as Spotify Connect or a line-in, and plays on a player outside its queue (see the [players README](../players/README.md#sleep-timer-announcements-and-audio-sources)). A player gets it from the source route (`serve_audio_source_stream`), also as a live HLS stream (see [A Stream without a Length as HLS](#a-stream-without-a-length-as-hls)) or as a part of a file (see [A Stream Asked for as a Part of a File](#a-stream-asked-for-as-a-part-of-a-file)), and a raw PCM consumer through `open_audio_source_stream()` or `get_stream()`.

- **Selection**: each stream of the source selects it on its plugin, with a token of its own (`on_source_selected`), and unselects it when it ends (`on_source_unselected`). Every stream opens the source in one place (`_open_audio_source_stream`, which returns an `AudioSourceStream`): it selects the source, claims its session, resolves its stream details and publishes what the source does to its audio. On the source route and as live HLS the plugin is told the owner of the source as the player, as the url's player can be a protocol bridge that is gone by the time the plugin uses its id; for a raw PCM consumer it is told that consumer. A refusal is logged with the protocol that asked for the stream. A probe (`HEAD`) is answered without the plugin. A request the plugin refuses, for a source it reports gone, or of a session that no longer plays gets a `404`, so the renderer gives up instead of retrying as it would on a `500`; any other failure to open the source gets a `404` as well, with one error line. A source whose stream fails before it started is taken off its player (`_release_unstarted_audio_source`), which would otherwise go on showing a source that never played. On the source route a stream has started once its response is prepared.
- **The end of a stream**: a newer request takes the source over, and the stream before it ends. A stream also ends when the source stops, and on the source route when its encode fails or the player closes the connection. While the source is silent, the route checks every second whether the source stopped or the player left.
- **Its audio**: it has no buffer, no volume normalization and no crossfade, and plays in the format of the source, at a sample rate the player takes (`_select_audio_source_pcm_format`). The source route applies the DSP of the player, starts with the silence of the head start of its protocol and adds silence again when the audio falls behind (`PlayerProtocol.live_stream_head_start`), and sends the PCM of the source without ffmpeg when the player takes it unchanged: as a WAV, or raw for a player that does not read a WAV header. A raw PCM consumer also gets it without ffmpeg when only the integer samples have to become floating point, as ffmpeg holds PCM back until it has a block of up to 0.1 s. Its pacing is described in [Pacing](#pacing).
- **Play times**: a source can know when each part of its audio has to be heard, as the AirPlay Receiver gets it from the sending device. Its plugin says so with `gives_play_times` and returns the times of an open stream from `get_audio_source_timing()`, as a `LiveTiming` (`helpers/live_timing.py`) that maps a position in the stream to a play time. A source that can be heard at any time, such as the line-in of a Sendspin device, can give times without `gives_play_times`: a Sendspin session plays it at an even pace with them, and an AirPlay session as it arrives.
  - A player whose protocol has `follows_source_play_times` (see [Players by Trait](#players-by-trait)) asks for them and plays the audio at those times. `LiveTimeline` (`helpers/live_timeline.py`) decides where each part of the audio goes and how the difference between the two clocks is made up for. Any other player plays the audio as it arrives.
  - While the plugin sends nothing, the stream is kept going with silence (`audio_source_silence_keepalive`). That silence takes up positions in the stream but has no play time, so each piece is reported to the plugin with `on_audio_source_silence()`: the stream it went into, how many frames the plugin had sent before it and how many frames of silence follow. The plugin adds it to its `LiveTiming`. Without that, everything after the gap would play at the wrong time.

## Stream Source Selection

A library track often has several copies: a local file, the same track on one or more streaming services, another account of the same service. `_get_stream_details` builds the candidates in `SourceSelection.get_streamdetail_candidates` (`source_selection.py`): each available mapping is expanded to the instances that can serve it (the mapped instance, then the other accounts of the same streaming catalog) and narrowed to the music sources the playback user may use. Of a streaming service those are the accounts closest to the user (`helpers/provider_access.py`): their own, else the ones shared with them by name, else the ones shared with all. `rank_stream_sources` (`stream_sources.py`, pure, no provider calls) then orders them, and `request_streamdetails` tries them in that order:

1. **The pin**: the copy the queue item's listing had for it (`QueueItem.origin`, see the player queues README) comes first, except in the `best_quality_per_track` mode. Audiobooks and podcast episodes keep their pin in every mode, so their progress stays on the account they were started from, and so does an item whose copy the play request asked for (marked `source_pinned`).
2. **Local first**: in the `prefer_local` mode, a non-streaming source (files, Plex, Subsonic, ...) before a streaming service.
3. **Own accounts**: the playback user's own music sources before shared ones.
4. **Channels**: a copy whose channels fit the playback target before one that does not. On a target that plays more than two channels that is a copy with more than two, on any other target a copy with at most two. So a lossy 5.1 copy plays before a lossless stereo one on a 5.1 player, and the stereo copy plays on a stereo player even when the 5.1 one is of a better quality. A copy whose channel count its provider does not report counts as stereo.
5. **Quality**: the quality tier (unknown, low and high bit rate lossy, lossless, hi-res), then the mapping's quality score, which carries a small bonus for local and in-library copies.
6. **Mapped instance**: the instance a copy is mapped on before another account standing in for it.
7. **Ids**: the instance id, then the item id, so equal copies are tried in the same order at every selection and across restarts.

What the target plays is read from the player of the queue at each selection (`StreamsAudio.queue_channel_count()`, see [Multi-channel Streams](#multi-channel-streams)): the most channels a track can play in there, as the stream details that settle the width of one item are not known yet. A group that gets a stereo stream counts as stereo, and a Sendspin group with a 5.1 or 7.1 layout as surround. An album chooses its source when it is queued, so it keeps the copies chosen for the player it was queued on when its queue moves to another one.

**Upgrade pass.** With `upgrade_below_quality` set, a first copy known to be below that tier gives way to every copy of a better tier: first the ones that reach the threshold, in the order above, then the others, the closer to the threshold the sooner.

- A copy whose channels do not fit the playback target is no upgrade while another copy does fit.
- A copy of unknown format is not taken to be below the threshold, and its format is learned when it streams.
- It is the only setting that relaxes the pin, local first and the own-account preference; a source the playback user may not use never serves them.
- Audiobooks and podcast episodes are left out, and so is an item whose copy the play request asked for.
- When the first copy of a library track is still below the threshold after that pass, the other streaming services are searched for a match, at most once per queue item and within one `STREAM_SLOT_MATCH_TIMEOUT` for the whole search, and the candidates are ranked again.
  - The search runs when an item's stream details are resolved, in practice the first time: for the item playback starts on that delays its start, for the items after it that is the next-track preparation, while the item before it plays.
  - A reselection around a source at its stream limit does not search for a better copy.
- A match is stored as an unclaimed mapping, so a playback-time match never merges library items; a match of unknown quality is only stored, as it can not be judged against the threshold, and later plays learn its quality.
- A track no service has keeps the chosen copy, and a service without a playable match is not searched for that track again for a week (a `mass.cache` entry, which every search for a copy writes and honours, keyed on the track's database id for a library track and on its uri for any other track).

**No playable copy.** A track without candidates whose own sources list every copy as unplayable (every mapping flagged unavailable, as a playlist entry its service only lists) is searched for on the other streaming services the playback user may use, with the same strict match, up to the first playable match and within one `UNPLAYABLE_TRACK_MATCH_TIMEOUT` for the whole search.

- While the provider proxy is active and library items are linked through MusicBrainz (the metadata setting `link_providers_via_musicbrainz`), the recording MusicBrainz links the track to is looked up in the proxy's aggregate first, never at the mirror, so the wait gains no MusicBrainz request, and within half of the search's time, so the search keeps time of its own. A service the recording links to is asked for that track, which is taken when the strict match holds; the services without such a track are searched. A linked track that is not the track, or can not be fetched, leaves its service to the search and is not remembered as a miss. The other searches for a copy have half the time and skip this step, as the aggregate may take up to five seconds.
- A service is searched even while it has no free stream slot, as the copy found waits for a slot like any other.
- A track whose copy is merely unreachable, its provider not loaded, is not searched, and neither is any track on a reselection around a source at its stream limit.
- The match is stored so a later play finds it without a search: on a library track as an unclaimed mapping, on any other track on a database row made from the track as its service lists it, with the match as an unclaimed mapping (`MediaControllerBase.store_found_copies`).
  - That row stays out of the user's library (no `in_library` flag is set for it and creating it signals no media item event; adding the match signals the usual update), and the queue finds it through the track's own mapping when it loads the track again.
- A service without a playable match is remembered as above, and the queue leaves such a playlist entry out once every service it would be searched on had none (see the player queues README).

**Every copy at its stream limit.** When every known copy of a track is at its stream limit while its audio is fetched for playback, `get_audio_buffer()` searches the other streaming services the playback user may use once: only those that can start a stream right now, up to the first playable match, and within `STREAM_SLOT_MATCH_TIMEOUT` or what is left of the wait for a slot, whichever is shorter. A service without a playable match is remembered as above, and a match on a library track is stored as an unclaimed mapping. The preparation of the next track does not search.

Accounts set to step in when a closer one is busy are ranked apart and follow all other candidates, so they only serve a stream that none of those can.

An account can also be busy outside Music Assistant, playing on a phone or in a car. Right before a source opens, its provider is asked for a device the stream must not take the account from (`MusicProvider.playing_elsewhere`), and told whether another candidate can still play the item. A device it names makes the candidate busy, and the error names that device when nothing else can play. When every candidate is busy, the last try goes to the best one that plays elsewhere rather than to a wait for a held slot: told that nothing else is left, its provider may let the stream take the account over, which starts at once.

Every candidate carries a short reason ("pinned", "own account", "hi-res 96/24", "upgrade: lossless 44.1/16 over lossy 320 kbps", ...), logged at debug level as the stream source order. An album picks its one source at enqueue time with `select_container_source`, which ranks whole listings in a similar way (local first, own accounts, a listing with every track, the largest share of copies whose channels fit, then quality); see the player queues README.

## Streaming Pipeline

```
Music Provider -> get_media_stream() -> FFmpeg (decode to raw PCM)
    -> AudioBuffer (raw PCM storage, analysis providers read it here)
    -> buffer.get_stream() -> Optional: gain stage (Automatic volume normalization of an item on an estimate)
    -> Optional: FFmpeg (volume normalization, limiter after a positive gain or a gain stage, speed, fade-in)
    -> Optional: Smart Fades (crossfade mixing between tracks)
    -> Optional: audio overlay (ffmpeg amix, on the flow stream and a radio station)
    -> FFmpeg (encode to output format with player-specific DSP)
    -> HTTP Response / Direct PCM stream
```

A live source skips the buffer and the steps up to the encode: `get_audio_source_stream()` hands its audio on as it arrives.

### Stream Entry Points

| Route or call | Handler | Serves |
|---------------|---------|--------|
| `/flow/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}` | `serve_queue_flow_stream` | The flow stream of a queue |
| `/single/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}`, `/single/{session_id}/{queue_id}/pos/{queue_index}/{player_id}.{fmt}` | `serve_queue_item_stream` | One queue item: a track or a radio station |
| `/source/{session_id}/{source_player_id}/{player_id}.{fmt}` | `serve_audio_source_stream` | A live source that plays on the player |
| `/announcement/{player_id}.{fmt}` | `serve_announcement_stream` | The announcement that waits for a player |
| `/live_announcement/{session_id}.wav` | `LiveAnnouncementManager.serve_stream` | The speech of a live announcement, for the announcement renderer (see [Inbound Audio](#inbound-audio)) |
| `GET /info` | `_handle_info_request` | The reachability probe (see [Network Architecture](#network-architecture)) |
| `get_stream()` | | Raw PCM of the same media, for player providers that consume it directly (see [Players by Trait](#players-by-trait)) |
| `open_audio_source_stream()` | | Selects a live source that plays on a player, so a raw PCM consumer can pick its format first |
| `get_item_stream()` | | The audio of one item as raw PCM, WAV, FLAC, MP3 or AAC, for a provider that needs it outside a queue (see [An Item outside a Queue](#an-item-outside-a-queue)) |
| `get_item_download()` | | The same audio as fast as it can be read, only from the user's own files (see [An Item outside a Queue](#an-item-outside-a-queue)) |

The flow, single and source routes also serve the parts of an HLS stream, under their url plus `/index.m3u8`, `/init.mp4` or `/<n>.m4s`, and plus `/media.m3u8` for a track as HLS (see [Audio Passthrough](#audio-passthrough)).

In the flow and single routes `queue_id` names the queue that plays and `player_id` who renders it: two roles, also when one queue id fills both. A stream is asked for under the id of a protocol, a player or a queue, and `PlayerController.get_output_protocol` turns that id into the protocol that renders it: its output format, DSP and stream callbacks apply. That is the protocol of the id itself, unless that protocol has another one render its streams (`PlayerProtocol.resolve_output_protocol`): a sync group answers with the protocol of its current leader, and with itself while it has none. A queue's id stands for the own protocol of the queue's player, whichever output the player has selected. A Sonos speaker names the queue's id in the items of a cloud load of its own queue or of a group's queue, so those of a group's queue follow a change of its leader; a stream over its stream url names the speaker.

Whether a queue plays as one continuous stream (flow mode) or one stream per item is decided at every play start by one rule, which `resolve_stream_url` and `get_stream` both apply. The playback method setting of the protocol decides: `PlayerProtocol.flow_mode` holds when it is "continuous", and `PlayerProtocol.playback_methods` and `default_playback_method` give what a protocol offers and what it plays without a choice. A radio station or a live source never plays in flow mode.

A flow stream plays in one format from its first track to its end: the sample rate of that track, snapped to a rate the player takes, and its bit depth, or 32-bit float when anything processes the audio (`select_flow_pcm_format`). Later tracks are converted to it, whatever their rate or bit depth. The stream ends early only before a radio station, which the queue controller then plays as a stream of its own. Outside flow mode, every item stream gets a format of its own (`select_pcm_format`).

Crossfade, the audio overlay and a declared tail overlap do not change that decision. A protocol mixes one item into the next in flow mode, and outside it only when it gets its next item ahead of time and plays gapless (`PlayerProtocol.mixes_item_boundaries`); any other protocol plays the tracks of a queue with crossfade on without it. The audio overlay plays on the flow stream, and on a radio station's own stream. The queue controller refuses to switch either on for a player whose playback method cannot play it, with an error that names the method to pick.

The codec of an HTTP stream is part of its url, so `resolve_stream_url` picks it as well, with `PlayerProtocol.output_codec_for`: the playback quality of the protocol, unless the media goes its own way.

- A live source and a radio station have a playback quality setting of their own.
- A radio station that follows its station, a podcast episode and an audiobook follow their source: one that is known to hold lossy audio (`LOSSY_SOURCE_CODECS`, read from the stream details of the item) is streamed in the compressed level of the protocol, when it has one. A podcast episode and an audiobook have no setting for this.
- An item that starts has been probed by then, an item that is up next has the stream details its provider gave, and an item further on has none loaded yet.
- The codec the stream details of an item name when it is first asked about in a playback session stands for that session, so a probe that comes later does not change the url a player got for the item.
- While they name none (they are not loaded, or the provider does not know the codec before the source is opened), nothing stands for the session: a podcast episode counts as lossy, as episodes are compressed audio in practice, and anything else takes the playback quality.
- The flow stream is not the stream of one item and takes the playback quality.
- An item with more than two channels goes out in another codec to a player that lists its 5.1 or 7.1 layout in that codec only (`ItemDelivery.multi_channel_codec`, see [Multi-channel Streams](#multi-channel-streams)). That stands for the session as well.
- A url that names a queue position plays whatever the queue holds there when it is fetched.
  - A radio station at that position does not set the codec of such a url.
  - A podcast episode or audiobook does: a player that addresses its items by position is told the codec of each item with its url, and plays items in different codecs after each other.
  - When the item at a position changes after the player was told, the url is answered with the item that is there now, in the codec the url names.
  - The url of an HLS stream names its codec too, but the item sets it when a part of its stream is asked for (`ItemDelivery.hls_codec`): a player that goes by the playlist does not depend on the codec in the url, and the stream details of an item further on in the queue are not loaded yet when its url is made. The codec in the url counts when that of the item does not go out as HLS.
- A file is one item in one codec, so an item that is fetched in another codec than before gets a file of its own.

A protocol declares what it plays in one list, `PlayerProtocol.playable_formats`: each entry a codec with the sample rates and bit depths the player plays it in.

- The playback quality levels of the protocol are the levels of those codecs (`playback_quality_codecs`).
- The sample rate and bit depth a stream is encoded in come from the formats of its codec, which `get_output_format` reads through `get_supported_sample_rates(codec)`. A protocol can play one codec in fewer sample rates or bit depths than another: a Sonos speaker takes WAV in 16 bit and FLAC in up to 24 bit. Audio with more bits than the codec takes on that player is brought down when it is encoded, with dither where it ends at 16 bit (`get_ffmpeg_resample_filter`). For lossless output, a source with fewer bits than the lowest bit depth the player lists for the chosen sample rate goes out in that lowest one, such as 16 bit music to a player that only takes 24 bit.
- Unless a protocol declares its sample rates (`declares_supported_sample_rates`), the sample rates setting of its player narrows the formats of every codec.
- A player that is told the PCM format over its own protocol, such as a slimproto player, plays the header of a WAV stream as audio (`reads_wav_header`). It gets WAV as raw PCM without a header, and the Content-Type of the stream states its sample rate, bit depth and channels.
- An entry can also name the ways the player takes a stream in its codec (`PlayableFormat.deliveries`): a stream without a length, a file, or an HLS stream, see below. Ways it names are the only ones: a Sonos S2 speaker that names HLS for FLAC gets FLAC in no other way.
- Where a stream can only go out in a way the player does not take its codec in, it goes out in the uncompressed level of the player instead (`PlayerProtocol.deliverable_codec`). That is only the stream of a universal group, which is one response without a length: a Sonos member set to FLAC gets it as WAV.

**Known limits:**

- A lossless episode whose url is made before its codec is known is sent in the compressed level.

### A Request for a Queue Stream

The routes keep a few records of the requests they serve, each for the playback session it was made in:

- The open requests of a queue, for an item and for the flow stream (`_open_streams`). They tell which items its players still fetch (`requested_item_ids()`), which sources a player left behind when it asks for another track (see [Buffer Lifecycle](#buffer-lifecycle)), and whether a player that dropped its stream asked for it again (below). When the queue moves on to another session, `close_superseded_streams()` aborts the open responses of the old one: some players (Sonos) sit out their old stream before they load the new session, and a response blocked in a write never notices that its session is gone.
- The items whose requests ended since the player last asked for another one (`_ended_item_streams`), whose sources that next request releases, and the items whose audio went out to a player in full (`served_to_end()`).
- What the first request settled for an item: whether its source counts as lossy and how it goes out, see above and [A Track as a File](#a-track-as-a-file).
- Per player, the flow or radio stream it got last and the bytes sent of it (`_stream_bytes_sent`).

`QueueStreamRequests` (`queue_stream_requests.py`) keeps these records, apart from what the first request settled for an item, which `ItemDelivery` keeps.

A player can close a stream that does not end by itself: the flow stream before it went out to its end, or the stream of a radio station. Unless the player was stopped or the queue moved on to another session, the player then has `LOST_STREAM_GRACE` seconds to ask for a stream of the session again. A polled player is polled first, and gets `LOST_STREAM_POLL_SETTLE` seconds more to report what that poll found. The player protocol can prevent a restart by returning `False` from `can_restart_lost_stream()`. The default allows it. HEOS refreshes its current source and allows a restart only when it reports local music, which includes Music Assistant's URL stream. If the check fails, the queue does not restart. When the player asked for no stream and still plays the queue, the queue restarts where it plays now, a radio station only while it is still the current item (`restart_lost_flow_stream()`, once per session and at most `LOST_FLOW_RESTART_LIMIT` times within `LOST_FLOW_RESTART_WINDOW` seconds).

- A player that asks to continue the flow stream or the stream of a radio station after the bytes it holds (a `Range` request) gets a `416`, and the queue restarts: a new stream can not continue the old one. A Cast receiver sends such a request after it lost the connection; an Android player (such as Fully Kiosk) sends one when it reopens a radio station, and gives up on a `200`.
- A flow stream that already went out to its end gets a `404`, as a player that opens it again (Sonos reconnects to a stream url that ended) would replay the current track. A range request gets a `416` instead, which lets a Cast receiver play out what it holds and finish.
- So does a GET for a radio item whose audio already went out to a player in full in the session (`served_to_end()`), such as a station whose source ended, other than for a part of an HLS stream. The queue then moves past the item (`move_past_ended_item()`): a player that opens its stream again would replay it over and over.
- A Cast receiver that reports a playback error has its queue restart the flow stream through `restart_lost_stream()`.
- A player that read a radio station as a part of a file up to the size it declares has its queue restart as well, while it still plays the queue (see [A Stream Asked for as a Part of a File](#a-stream-asked-for-as-a-part-of-a-file)).

### Titles in the Stream

The player is told to play the flow stream as "Music Assistant", not as its first track (`without_track_info()`), as most players keep showing what they were told at the start.

A stream without an end plays more than one title, so it can carry the title of what it plays now as ICY metadata, framed into its audio (`_IcyFraming`). It does when the player asks for it (`Icy-MetaData: 1`) and the ICY metadata setting of its protocol (`PlayerProtocol.icy_metadata`) is on: basic for the title, full for the image too. That one setting counts for each of these streams:

- The flow stream, with the title shown for the item the stream plays now, not for the item that is being buffered.
- The stream of a radio station.
- The stream of a live source, with the title its plugin reports for what it plays now (`AudioSourceSession.stream_metadata`), or the name of the source until it reports one.

The setting is off by default, as some players that ask for the metadata handle it badly. `PlayerProtocol.default_icy_metadata` turns it on for a player that is known to show the titles, and leaves the setting out for one that never asks for them or gets them in another way.

Any other stream carries none, and neither does a live HLS stream (see [A Stream without a Length as HLS](#a-stream-without-a-length-as-hls)).

### The Length of a Stream

An HTTP stream declares no `Content-Length`: it ends when its audio does. Three traits of a player's protocol change that, and none is a setting: a user can only try others for a while, see [Players by Trait](#players-by-trait):

- A player that is built around files (`PlaybackQuirk.FETCHES_FILES`, see [Players by Trait](#players-by-trait)) gets a track, a podcast episode or an audiobook as a file with its real length, see below.
  - A player whose playable formats name HLS for a codec (FLAC, or Dolby Digital Plus for 5.1) gets them in that codec as an HLS stream, which declares its length in its playlist.
  - When it takes the codec only as HLS, everything without a length in that codec goes out as a live HLS stream: the flow stream, a radio station, a live source, and an item that can not declare its length, see below.
  - A Bluesound player gets no HLS: hi-res FLAC does not start on it that way. A track in FLAC goes out to it as a stream without a length, also when it plays track by track.
- A player that stops or loops the audio without a length (`PlaybackQuirk.REQUIRES_CONTENT_LENGTH`, see [Players by Trait](#players-by-trait)) gets one on every stream that has none of its own.
  - The flow stream, a live source and a single item declare 12 hours of audio (`declared_stream_size()`, `DECLARED_STREAM_LENGTH_SECONDS`), and the stream of a universal group 4 GiB: a length they never reach.
  - Such a player drops the audio it still holds when its stream closes, so a stream stays open until the player has played out what it received (at most `STREAM_MAX_LEAD_OUT_SECONDS`) and is then closed: a single item once its audio is sent, after the route released the item, and the flow stream at the end of the queue. A single item is played out once the player's position reaches what the stream sent, or the queue no longer plays it: it moved on to another item or another session, or it paused or stopped.
  - An announcement is rendered in full and sent with its real length, as is every part of an HLS stream.
- A player that asks for a live source or a radio station as a part of a file (`PlaybackQuirk.REQUIRES_CONTENT_RANGE`) gets that part of a file that declares those 12 hours, or less audio where they pass 2 GiB, see [A Stream Asked for as a Part of a File](#a-stream-asked-for-as-a-part-of-a-file).

#### Players by Trait

The traits are properties of a player's protocol (`PlayerProtocol`, `PlaybackQuirk`, `Delivery` and `PlayableFormat` in `models/player_protocol.py`), which each provider sets in its `player.py`. It declares the quirks of a player in `default_playback_quirks`, and the server reads them from `playback_quirks`.

None of the quirks is a setting, as a user can not tell which ones a player needs. On the advice of a maintainer a user can try others in the troubleshooter of the player (under the problem that is not listed): the players controller keeps those in memory only (`override_playback_quirks`), `playback_quirks` returns them instead of the declared ones, and they are gone when the server restarts. What helps then goes into `default_playback_quirks` for that model.

| Trait | What the player gets | Players |
|-------|----------------------|---------|
| `PlaybackQuirk.FETCHES_FILES` | A track, a podcast episode or an audiobook as a file with its real length | Sonos S1 and S2 speakers, DLNA renderers, MusicCast devices, WiiM devices, Raumfeld rooms, Bluesound players and Cast devices |
| `Delivery.HLS` in the `PlayableFormat.deliveries` of a codec | A track, a podcast episode or an audiobook in that codec as an HLS stream with its length | For FLAC only: Sonos S2 speakers and Cast devices |
| `Delivery.HLS` without `Delivery.STREAM` | Every stream without a length in that codec as a live HLS stream | For FLAC only: Sonos S2 speakers and Cast devices. A Cast device only takes FLAC as HLS when it is one of Google or Samsung, or a group of those; any other gets it as a stream. So does a single Chromecast Audio or Nest Hub with a pair above 16 bit or 48 kHz selected in its sample rates setting, as it plays hi-res FLAC only that way; over HLS, FLAC goes up to 24 bit on a Samsung device and is 16 bit on any other Cast device. A group that was handed an HLS stream keeps HLS until a new playback starts on it, whoever joins it |
| `Delivery.STREAM` | A stream without a length, for what goes out in no other way | Every player, apart from a codec it takes only as HLS |
| None: the provider calls `get_stream()` | Raw PCM of the same media | AirPlay, Sendspin, Snapcast, the MSX bridge and the universal group |
| `follows_source_play_times` | The play times of a live source that gives them, and its audio as early as the source can send it (see [Live Sources](#live-sources)) | AirPlay and Sendspin |
| `keeps_live_source_reserve` | A live source at playback speed from its first audio on, without the half second that other players get at once (see [Pacing](#pacing)) | AirPlay |
| `PlaybackQuirk.REQUIRES_CONTENT_LENGTH` | A length it never reaches on every stream that has none of its own | Bluesound, Samsung WAM and Yandex Station |
| `PlaybackQuirk.REQUIRES_CONTENT_RANGE` | The first bytes of a live source or a radio station as a part of a file with a declared size, when it asks for them with a `Range` that names both ends | The Cambridge Audio NP30 as a DLNA renderer |
| `PlaybackQuirk.KEEPS_OLD_NEXT_TRACK` | An empty next track before new media starts, so it does not go on into the old one afterwards. Only the DLNA provider reads this quirk, so only a DLNA renderer has it to try (`applicable_playback_quirks`) | gmrender-resurrect as a DLNA renderer. UPnP has no action to clear a next track, and a HiFi Rose plays nothing after an empty one |
| `PlaybackQuirk.REQUIRES_COMPLETE_FILES` | A file that keeps its declared size when its audio ends short | Cast devices and Bluesound players, which drop the audio they hold when a body ends short, Sonos S1 speakers and every Sonos speaker as a DLNA renderer, as an S1 speaker beeps at a WAV file that ends short, and the DLNA renderer of AirScreen, which plays the track again |
| `PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE` | A data size of zero in the header of a WAV stream whose length is unknown, where every other player gets 0xFFFFFFFF | HEOS devices, which stop near 2 GiB of audio at 0xFFFFFFFF |
| `can_seek_in_file` | A seek by Music Assistant in a file or an HLS stream goes to the player's own seek | WiiM devices; Sonos S2 speakers, DLNA renderers, Bluesound players and Google Cast devices that are not a group, while the device reports it can seek |
| `PlayableFormat.passthrough` | Audio passthrough of a local file in a format it decodes itself, when its setting asks for that (see [Audio Passthrough](#audio-passthrough)) | Sonos soundbars with Dolby Atmos |
| `needs_short_hls_segments` | Segments of two seconds instead of ten in an HLS stream with its length (see [A Track as HLS](#a-track-as-hls)) | Cast devices, as a Chromecast Audio stays silent when it can not hold two segments of loud music |
| `on_file_requested_again` | Its state read back from the device after it resumed or seeked by itself in a file | DLNA renderers, WiiM devices, Sonos S1 speakers, Raumfeld rooms and Bluesound players |
| `default_icy_metadata` | The titles inside its streams without an end unless the user turns that off, or no setting for it when it is None (see [Titles in the Stream](#titles-in-the-stream)) | On: Sonos S1 and S2 speakers and Raumfeld rooms. None: Cast devices, squeezelite players, MusicCast devices, Samsung WAM speakers, Fully Kiosk and ESPHome media players |

#### The Length of a Source

`AudioBuffer.source_duration` is the length of the whole item as an earlier stream measured it or its source reports it, with its fraction of a second, known once its first audio is in. It is None when no length was measured and the source reports none, or one that ffmpeg only estimated from the bit rate.

- A provider that is the source of a custom stream itself, and knows the exact length of the audio it hands over, reports it with `StreamsController.report_source_length()` from that stream; its length stands over every other.
- A track gets the length an earlier stream measured: every stream that decodes a track from its start to its end keeps what it measured for a year, under the uri of the provider's item (`store_measured_duration` in `helpers/audio.py`). It is looked up while the source is opened and never waited for, and it stands over the length ffmpeg reads, which can be rounded to whole seconds or a little off.
- Only a length ffmpeg reads that is more than `MEASURED_LENGTH_TOLERANCE_SECONDS` (in `source_length.py`) from the measured one stands over it: the audio behind the item is another then (a replaced file, another version of the track), and the stream that decodes it to its end replaces the measured length.
- A stream that starts at a position its seek only lands near (a seek by byte offset, or one the source takes itself) gets neither the length ffmpeg reads nor a measured one: such a stream may hold more audio than the length of the whole item leaves from that position.
- A source that ffmpeg loops (`-stream_loop` in its input args: an ambient sound, an HLS station) gets no length from ffmpeg, which reports the length of one pass of its input (`FFMpeg.parsed_duration` stays None).

### A Track as a File

A player that is built around files (`PlaybackQuirk.FETCHES_FILES`) wants the length of a track up front, and pauses, resumes and seeks by asking for a part of the file. For such a player `serve_queue_item_stream` serves a track as a WAV or an MP3 file: a `Content-Length`, `Accept-Ranges: bytes`, and a `206` for a `Range` request. A podcast episode and an audiobook are served the same way, and what is said of a track below holds for them. The flow stream, a radio station and a live source are never a file.

`ItemDelivery.item_delivery` (`delivery.py`) decides: an item goes out in the first way the player takes its codec in (`PlayerProtocol.deliveries_for`: the ways its playable formats name and only those, else a file for a player that fetches files, and a stream last) that the item can have, else as a stream without a length.

#### Which Items Are Files

A file asks for a known duration, WAV or MP3 as output codec (the two whose size is known before the audio is encoded), normal playback speed, a source that can seek and no declared tail overlap, and no mix with its neighbours for a player that needs its files complete (see below). The fade-in of a resume gives way: an item that goes out as a file or an HLS stream plays without it, as the player reads it from many positions. Everything else keeps the stream without a length. So does:

- An item that plays at another speed: how long its audio is after the change of speed is not known up front.
- An item whose WAV file would pass 4 GiB, the most the header of a WAV file can count (`fits_in_file`): 6 hours and 45 minutes at 44.1 kHz in 16 bit, a little over 4 hours at 48 kHz in 24 bit. An MP3 file has no such limit.
- A podcast episode whose source has not told how long its audio is (`source_length_is_known`): one whose source gives no length at all, or none within `SOURCE_LENGTH_WAIT` of the first request for its audio. See [The Declared Length](#the-declared-length).

The choice is made once. What the first request for the audio of an item is answered with stands for the rest of the playback session of its queue: a duration that only becomes known while the item plays, or a setting that changes, does not turn the stream a player holds into a file, or its file into a stream. One thing is asked again at every request, because it is about the next play of an item within the same session: a track that comes around again with the mixes of its play before (see [A Track with Its Mixes](#a-track-with-its-mixes)) gets a stream, whatever it got before.

Whoever asks before that request settles nothing. A probe (`HEAD`) is answered from what is known then, and settles neither how the item goes out nor the length of its file: a later probe gets the same answer, but the first request for the audio from the first byte declares the length again, from what is known by then. A first request for another part keeps the size the probe told, as the player counts on it.

A provider that tells its player whether an item can be fetched in parts (`stream_url_serves_as_file`) gets the answer the request is expected to get. That answer checks the size of the file too, in the format the item will be sent in (`StreamsAudio.item_output_format`), and in the largest format the player takes for an item whose stream details are not loaded yet, so it can turn out too careful for an item that is not loaded.

For a podcast episode whose source is not open yet that answer counts on a length: the first request for the audio of such an episode opens its source and waits until it told its length before it is answered, for `SOURCE_LENGTH_WAIT` at most (`_wait_for_source_length`). A source tells its length with its first audio, so that wait ends before its buffer is ready to play, and it costs the player no time, as no audio can be sent before the source is open. A source that takes longer goes on opening for the stream the request then gets. A probe of such an episode is answered as a stream.

#### Encoding a Part

- The file is virtual. Every request that needs audio gets an encode of its own, read from the track's `AudioBuffer` at the position that belongs to the byte offset, and that encode ends with its connection. Nothing goes to disk; only the first megabyte of a file is kept in memory, because players ask for the start again before they resume or seek.
- The same offset always gives the same audio. A player may put the bytes of different requests next to each other, so an encode starts a second or more before the part that is asked, and drops what comes before it: filters and resamplers have settled by then. It starts on a whole frame of every format the audio passes through, which for a WAV file is a whole second. What is left is dither, when a WAV file goes from more bits to 16.
- An MP3 file is a row of frames at a constant bit rate and nothing else: no tag, no Xing header, and no bit reservoir, so no frame holds audio of another one. An encode starts, a second or more before the part, on a frame that sits at the same offset in the whole file, and the encoder gets its audio without dither, so its frames are the very bytes of one encode of the whole file (`MP3_BLOCK_FRAMES` and `mp3_frame_offset` in `file_stream.py` hold the arithmetic). The last 128 bytes, where a renderer looks for an ID3v1 tag before it plays or seeks, are answered with zeros without an encode, also for a renderer that asks for them at the end of a size the file had before its audio ended short of it.

#### The Declared Length

- The declared length is exact when the track was decoded to its end before the first request for its audio. Else the length of its source is declared (`AudioBuffer.source_duration`): as it is when that length is exact (`AudioBuffer.source_duration_exact`: the provider of a custom stream reported it, or an earlier stream measured it), and with `PRECISE_LENGTH_MARGIN` on top when ffmpeg read it from a header to a fraction of a second, for the little more audio a source decodes to. It is the length of the audio that plays. The duration of the item and the one its provider gives (the stream details) can be those of another version of the song, as with a library item that has several, so they only count when they say there is more: when one of them is longer than rounding the source's length explains (by more than half a second), or when the source reports no length or one ffmpeg read in whole seconds, was not opened yet when the first request comes, or starts at a position its seek only lands near, the longest of the three plus a second is declared. More audio than declared is cut off, and logged with how much it is.
- A podcast episode does not go by its listed duration. A feed lists an episode without the ads its host adds to every download, so the audio that plays can be minutes longer.
  - The stream of an episode takes the length ffmpeg reads from its source whenever that is longer than the listed one (`take_source_length` in `source_length.py`), also when ffmpeg estimated it. Such an estimate is the size of the file divided by the bit rate of its first frames: exact for audio at a constant bit rate, and kept in whole seconds.
  - An episode is only a file once its source told a length (`AudioBuffer.source_length_read`, or a length of its own in `AudioBuffer.source_duration`) or was read to its end. Until its source is open only the feed's duration is known, which is why the first request for its audio waits for the source, and a source without a size (a stream its provider pipes in, a server that sends no size) gives ffmpeg nothing to estimate from: such an episode keeps the stream without a length.

**Known limits:**

- A podcast episode whose source is not open yet, counted on to have a length: when the source then tells no length, or not in time, the player was told it gets a file and gets a stream without a length. Nothing corrects what it was told.
- The length ffmpeg estimates for a podcast episode: the estimate is wrong, either way, for audio at a variable bit rate in a file without a header that holds its length, and an episode in such a file is declared too short or too long.

#### Seeking

- A file starts where its item starts. After a seek by Music Assistant that starts a new playback, and for a podcast episode or audiobook that goes on where it was left, it holds the rest of the item from that position, and that is all a player can seek in by itself. A seek by Music Assistant to a position the file holds goes to the player's own seek when its protocol can seek in what it plays now (`PlayerProtocol.can_seek_in_file`, `StreamsController.sent_in_parts`): the player asks for the part at that position, as for a seek of its own, and the playback session and the file stay (see the player queues README). An audiobook of several parts is one file: a request for a part of it reads the book from the position that belongs to the byte offset, which its stream finds in the part that holds it, by the durations its provider lists for the parts (`get_parts_from_position`).
- A file or HLS stream keeps the position it starts at (`start_position`), and a part of it is read from there. The next play of a track that repeats itself loads while the play before it runs on, and moves the start of the stream details to that of the next play.
  - A request for a file from its first byte (a GET or a probe) is looked up by the start of the stream details, as is the playlist of an HLS stream. Any other part of a file is of the play the player is in: it is looked up by the start the queue keeps of that play (`current_play_start`), then by any start of the item in the playback session (`KeptStreams.get` with `any_start`), and a file made for it starts there. Both plays have the same url, so a range of the next play before the player counts back from 0 would go to the file of the play before it: a Sonos speaker asks for the next file only once it has all of the current one, with one GET from its first byte, while a seek or a resume in the current one is a GET without a range followed by one range, so the ranges it asks in that time are of the play that runs.
  - Every other part of an HLS stream names the start of its stream (`?start=`, which the playlist of a stream that starts further in adds to its init segment and its segments), and goes to that stream while it is kept. Otherwise it goes to the stream from the start of the stream details, as the playlist does: a stream is never made from a start a player names, which would get around the readrate pacing.
  - A Sonos speaker reads the playlist of the play it is in again before it fetches the next track, and takes the segments it has not fetched yet for more of that play. So the Sonos provider puts the round of a repeat in each playlist url (`?round=`, 0 for the first play of the item in its load), and the playlist url of round 0 is looked up by the start the queue keeps of the play that runs, as a range of a file is. A later round, and a url that names no round (every other player), gets the playlist from the start of the stream details.
- A fade into a track moves the position its stream counts from. A player that fetches ahead has the next track with its fade while the track before it still plays, and a seek in that one has the queue load the next track again. The stream that is kept of the next track (`MixedTrack.start_after_fade`) then tells the queue where the track starts (`StreamsController.start_after_fade`), for as long as the player would get that stream: not in another playback session, and not for a track that comes around again in a stream of its own.

#### When the Audio Ends Short

- Audio that ends before the declared length ends the file in one of two ways.
  - For most players the body just ends; from then on the file has its real size, and a request at or past it gets a `416` with that size.
  - A player that takes that answer as an error instead of as the end of the track (`PlaybackQuirk.REQUIRES_COMPLETE_FILES`, see [Players by Trait](#players-by-trait)) gets a file that keeps its declared size: the rest of the body is silence, and so is every later part at or past the end of the audio (`FileStream.audio_end`), which is answered without an encode.
    - `FileStream.silence` makes it from the offsets alone, so the same offset keeps giving the same bytes: zeros in a WAV file, and in an MP3 file the frames it has there, each a header as the encoder writes it for a frame of silence and no audio data. It starts where the encode really ended, so the size is exact whatever a resampler rounds.
  - Only a source that was read out for a player that stayed ends a file either way: an encode also ends when its audio is taken away, its player hangs up or the session is replaced, and then nothing is filled and no size is set.
  - A file that misses more than `MAX_FILL_SECONDS` of audio is not filled either and ends as it does for every other player: its item lists far more than the audio that plays has (a preview of a track), and ending early costs the player no more than the audio it still holds.
  - A file with a mix (below) ends early on purpose and is never filled, so `item_delivery` gives such a player no file for a track that is mixed with its neighbours.

#### Pacing of a File

- Pacing of a file stays with ffmpeg, and only audio the file never sent before counts against it.
  - A file keeps the parts it handed to players, and sends audio it has not sent before no further ahead than its allowance (see [Pacing](#pacing)), counted as the length of all the distinct parts it sent.
  - An encode gets at once the audio from where it starts up to where the stretch the file sent there ends, plus the credit of the file: what is left of its allowance, at most its head start. After that it runs at playback speed, so credit builds by `ALLOWANCE_RATE` - 1 seconds per second of listening.
  - So a request that a player drops before it gets any audio costs nothing, a player that seeks back or takes over a group gets what was sent at once, any number of times, and a seek forward right after a start gets little.
  - However a player asks for the parts of a file, it can never pull the file faster than (its length - its head start) / `ALLOWANCE_RATE`.

#### Several Players and Groups

- One encode runs per file and address: a request for another part ends the one before it from the same address. A request from another address is another player (a speaker that leaves a group asks for its own part as it goes, and the new leader of a group asks a few seconds behind where the old one got) and runs beside it until that player hangs up, when its part starts in the stretch the running encodes read in: it gets audio that left before, and then runs along. A request for any other part takes the file over: it ends every encode that runs, and the encodes after it read in the stretch its part starts in. So audio that was not sent yet only leaves at the end of one stretch, within the allowance of the file, however many addresses ask. Behind a proxy every request has the same address. A player has three files at most, though one that is being read is never dropped, and they go when the queue stops. Those of an earlier playback session also go when the queue reaches its end, is cleared or its items are replaced.
- A file is kept under the id its url names. The protocol that id resolves to (`PlayerController.get_output_protocol`) renders each part and gets the callbacks; for a sync group that is the protocol of its leader now. So a group that changes its leader goes on with the same file: its formats stay those it was made with, and the parts after the change get the DSP of the new leader.

#### A Player that Resumes by Itself

- A GET for a file the player fetched before (a probe does not count), of the item the queue plays now, means the player resumed or seeked by itself: the stream calls `PlayerProtocol.on_file_requested_again`. A player that does not report its new position by itself (see [Players by Trait](#players-by-trait)) reads its state back from the device then.
- A stream without a length has no parts to ask for. A Sonos speaker that is told to play on at the speaker itself after a pause in such an item asks for the item again, and would go on to the next one. Its provider takes that second request (`on_queue_position_served`) as the sign to load the item again at the position the speaker reports, unless the item goes out as a live HLS stream that waits for the speaker (`StreamsController.pauses_in_place`): the speaker plays on in that by itself.

#### A Track with Its Mixes

In a queue with crossfade or smart fades the stream of a track is more than the track: it starts with the end of the mix that the track before it began (the lead-in), and it ends with the first part of the mix into the track after it. `get_queue_item_stream_with_smartfade` makes those mixes once and live, as for every player. `MixedTrack` runs that stream as passes and keeps what the mixes yield, so a file can be cut from it:

- A pass that plays the track from its start takes the fade into it, which becomes the lead-in of the file. The track's own audio goes to the request that drives the pass, at the pace of that request. From the moment the track is read to its end the pass runs on by itself: the held tail and the mix are kept as the end of the file, and the rest of the mix goes to the next track as for any stream.
- A later request gets the lead-in and the end from memory, and the audio between them from the track's buffer. When the end has not been made yet it runs a pass of its own from its position (`start_ms`), which takes no fade into the track and stores no duration. A pass ends with its request, unless it is making a lead-in or an end.
- One pass runs at a time. While it runs for a player that is still there, a request of another player reads beside it: the track's own audio from the buffer, up to where a pass starts at the latest or as far as a pass has passed the track's own audio, and the end once it is kept. When that request gets further first, a pass that waits for no request takes the place of the running one: it reads the track on as its source delivers it and makes the end, and every request reads the track's own audio behind it from the buffer, the one that drove the pass as well. So no request waits for another player to read on, nor for a source that still delivers the track to have delivered all of it. A request that waits for a mix looks every half second whether its player is still there, and a pass that waits for no request makes no mix once every player has gone.
- The track's own audio is read from a whole number of seconds after the lead-in, one to two seconds before the audio that is asked: a whole frame in every format, so the same samples as in the pass from the start, at the same volume normalization gain (see Volume Normalization). The tail that is held back for a fade is cut at exactly the fade window, so every pass starts the fade at the same moment. A pass never starts inside that tail: a request into the last seconds of a track reads the track from before it, so the mix is the one a playthrough makes. A source that still delivers the track has its audio passed on before the tail is held back, so a pass can have handed out audio of the tail. A pass after it then starts just before that audio, and the end starts after it: what a request got as the track's own audio stays that for every request.
- The file declares the track from its start to its end, and four seconds more where smart fades use the analysis, which can slow the end of a track down. Once the fade into the track is known the size is what the fade left of the track, and once the end is made it is the real size. The body ends where the mix has taken over.
- Kept as PCM, for the track that plays and the one after it: the lead-in and the end, each at most the fade window (8 seconds by default; with smart fades 45, or 25 without analysis).
- A track that comes around again while its file is still kept (a queue that repeats one track, or two) would get the file of its play before, with those mixes in it. Such a queue keeps the stream without a length.

An item that declares a tail overlap keeps the stream without a length. The track it plays into is a file that starts with that mix.

### A Track as HLS

A player whose playable formats name HLS for a codec (`Delivery.HLS`, for the `HLS_CODECS`: FLAC and Dolby Digital Plus, see [Players by Trait](#players-by-trait)) gets a track, a podcast episode or an audiobook in that codec as an HLS stream (`hls_stream.py`): a VOD playlist of segments of that codec in fragmented MP4. Like a file it declares its length, and the player pauses, resumes, seeks and hands a group over to another leader by asking for a segment. A seek by Music Assistant goes to the player's own seek, as in a file (`PlayerProtocol.can_seek_in_file`). Unlike a file its size need not be known before its audio is encoded, which is why FLAC goes out this way.

The item meets what a file asks, apart from the codec: a known duration, normal playback speed, a source that can seek, no declared tail overlap, and for a podcast episode a source that told its length. Anything else is a stream without a length: a live HLS stream for a player that takes the codec only as HLS (below), else the stream as it is.

- The url ends in `/index.m3u8` (a Sonos speaker goes by the extension of a url), and `resolve_stream_url` only hands it out for an item that goes out as HLS, with its length or live. The url commits the item to HLS only: as for a file, the first request for its audio settles which of the two, with the stream details it then has (a cloud queue hands out the urls of the next items before those are known). A provider that asks before (`StreamsController.serves_in_parts`, which counts a file as well) gets the answer that request is expected to give. The playlist, the init segment (`init.mp4`) and the segments (`<n>.m4s`) are answered under that url, for an item named by its id or by its position, and so is `media.m3u8`: the playlist with the segments, which only the playlist of a passed through item names (see [Audio Passthrough](#audio-passthrough)). A url in a codec that is no HLS codec is answered with a `404`. Every part allows any origin (`Access-Control-Allow-Origin`): a Cast receiver fetches them from the web page of its app, which reads nothing else. Every part also names the item (`icy-name`), as a file does.
- A segment is ten seconds of audio: a hundred FLAC frames of a tenth of a second. A source that hands its audio over at playback pace (`StreamDetails.is_realtime`: the Spotify soloist backend, YouTube Music) gets segments of two seconds (`SHORT_SEGMENT_SECONDS`): a segment is answered once all of its audio is encoded, such a source takes as long as a segment lasts to deliver it, a new run of such a source makes two segments before it answers (below), and a Sonos speaker gives up on a segment after about 10 seconds. A player that can not hold two long segments (`PlayerProtocol.needs_short_hls_segments`: Cast devices) gets segments of two seconds of every source. The length is set when the stream is made. The playlist lists the segments of the declared length, which is the one a file declares, with the same margins and four seconds more where smart fades use the analysis.
- An encode runs from the segment a player asks for on (a run), for as long as the player asks for one segment after the other, and its fragments are cut into the segments, with their `tfdt` and `mfhd` set to their place in the stream. It reads from a second before its first segment (from the start for the first segment of the stream), and its encoder drops that second (`-ss`), so its first segment starts exactly on its boundary; it ends at the declared length (`-t`). Within a run the audio is one encode, with the same filters, dither and volume normalization throughout.
  - A request for a segment that the run does not reach within the kept seconds (a seek) starts a new run there.
  - For a source at playback pace a run only makes its next segment, as it would keep the player waiting as long as the audio in between lasts: a request for any other starts a new run, and the buffer of the item serves it from what the source delivered, or opens the source at that position. Such a new run answers its first segment once it made the segment after it as well, or the audio ended.
  - A player that starts in the middle of a segment (a seek) holds only the rest of it, and from a source at playback pace the next segment would come a whole segment later: a Sonos speaker does not wait for it, but plays on by its clock and skips what comes late, at every segment boundary from then on. With the next segment in hand the player gets it as soon as it asks, and every later one before it needs it. That costs one segment of waiting when the source has to be opened, and nothing when the buffer holds the audio (a seek back, a resume after a long pause).
  - A play of the item from its start does not wait for the segment after its first, as its player plays that one from its start: the first request of the stream for its first segment, and a request for the first segment after the last one (a repeat of the item).
  - The segments of the last 30 seconds (`KEPT_SECONDS`) are kept in memory for a player that asks for one again.
  - A run that no player asks anything of for `RUN_IDLE_TIMEOUT` ends, as the encode of a file ends with the request of a player that pauses.
- The init segment is the same for every encode of a format. It comes from a short encode of silence, which also gives the fragment that stands in for the segments past the end of the audio.
- Dolby Digital Plus (E-AC-3 at 1024 kbit/s) carries the 5.1 of an item with more than two channels (see [Multi-channel Streams](#multi-channel-streams)). What depends on the codec is in one table (`DOLBY_DIGITAL_CODECS` in `helpers/ffmpeg.py`: the encoder, its bit rate and the samples of a frame), and a codec in that table is an HLS codec. It is 48 kHz only, in frames of 1536 samples, and a segment is a whole number of them: eight seconds (`DOLBY_DIGITAL_SEGMENT_SECONDS`, 250 frames), and four where a FLAC stream has segments of two (`DOLBY_DIGITAL_SHORT_SEGMENT_SECONDS`, 125 frames). From a source at playback pace a new run waits for two segments, within the 10 seconds a Sonos speaker waits.
  - The init segment describes the first frame, so ffmpeg writes it after that frame (`delay_moov`). The encoder starts 256 samples ahead of its audio, and those stay in the timeline of the stream (`-avoid_negative_ts make_zero`): the one entry of the edit list starts at 0 and skips none of them. That is the form ffmpeg's own HLS muxer writes and a Sonos soundbar plays. So the audio of every run sits 256 samples late, and the last segment of a run is that much longer than the playlist says.
  - A Dolby Digital decoder changes the volume of a stream by the dialogue level it is marked with (`dialnorm`). A speaker brings that level to -20 dB, so the stream is marked at -20 dB: it then plays as loud as the same audio in FLAC, where the default of ffmpeg (-31 dB) plays 11 dB louder.
  - The codec has no frame shorter than 1536 samples, so two Dolby Digital Plus items do not follow each other gapless, as two in FLAC do. The last frame of an item is filled up with silence: with the 256 samples the next item starts with, that is up to 32 milliseconds between the two. And the encoder adds no frame for the 256 samples its audio is late: when the last frame has less room left than that, the rest of the audio is lost, up to 5 milliseconds for an item that is a whole number of frames.
  - Where the segments of two runs meet (a resume after the run ended, every segment of a source at playback pace that a new run makes), the first 256 samples of the second run are those of an encoder that starts, which can be heard as a short dip.
- Audio that ends before the declared length ends in a short segment, and every listed segment after it is a fragment of one frame of silence, 64 samples in FLAC and 1536 in Dolby Digital Plus (`end_fragment_samples`): a player that gets an error for such a segment cuts the end of the track off, and silence up to the declared length would put a gap into a crossfade. The first of them starts at the sample where the audio ended and each next one where the one before ended, so the timeline of the stream (`tfdt`) has no gap, which a player that plays the fragments as one stream (Cast) can stall on. A track that is mixed with its neighbours is cut from its `MixedTrack` as a file is, and ends where the mix takes over.
- Pacing (see the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md)): a request for a segment is held before it is answered (`HlsStream.hold_seconds`).
  - A segment the stream never sent counts against the allowance of a file (see [Pacing](#pacing)), from the first request for a segment on; a segment sent before is free once its own hold is over.
  - A segment also waits until it starts within `LEAD_CAP_SECONDS` of where the player is estimated to play: the end of the segment its current run of requests started at (a player that starts, resumes or seeks plays somewhere in it), plus the time since. So a player that asks for every listed segment at once keeps the allowance for a seek.
  - The first segment of an item is answered at once, and the encode itself runs no further ahead than the segments that are asked for, apart from the segment a new run of a source at playback pace makes after its first: it is kept, and counts once it is asked for.
  - A listed segment past the end of the audio carries none and is answered without a hold: a Sonos speaker asks for the next item only once it has every listed segment of this one, and a track mixed with the next ends short of its declared length by the length of the mix.
  - Once the source was read out, a request for the next segment of the run makes it before its hold, which tells whether the audio ended before it.
- An HLS stream is kept under the id its url names, three per player at most, though one that is being read is never dropped, and they go when the queue stops, as files do.

### Audio Passthrough

Some formats carry more than the channels a decoder on the server gets out of them: Dolby Digital Plus drops its Atmos layer. A player that decodes such a format itself declares it (`PlayableFormat.passthrough`), and then has the `passthrough_formats` setting, which lists the formats that can be passed through to it. The formats are in one table (`PASSTHROUGH_FORMATS` in `passthrough.py`: codec, ffprobe profile, sample rate and channels); the id of each is what the setting stores, so it never changes. The setting shows with the 5.1 output channels only.

- **Which items.** A track in one file of a provider that is no streaming service and opens the file itself (`open_local_file`): the audio of a streaming service is never handed on as it came (see the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md)), and a network drive that is read by url keeps the normal stream. ffprobe tells the format of the audio stream when the stream details of the item are resolved, and only for a player with a format picked and a file whose extension can hold one of the formats. The codec in the library is not used, as it can be that of a cover inside the file. The stream details get the format that was found.
- **When.** `ItemDelivery.passes_through()` decides per item. The player plays alone and gets the channels of the file, and the item goes out as an HLS stream with its length: no flow stream, no other playback speed, no audio overlay, and no fade from the item before that is mixed or being mixed. The first answer stands for the playback session, apart from a player that gets company. Anything else gets the normal stream.
- **How.** The compressed frames are copied (`-c:a copy`) into the segments of [A Track as HLS](#a-track-as-hls), with the same pacing. Every run of the copy gives the same bytes, so a new run has none of the seams of a new encode. The init segment comes from a copy of the first frame, as it describes the source, and the playlist has the length of the file. A start position is brought back to the frame that plays there. A run opens the file ten seconds early and drops the frames up to its first one, as a container can only be entered at certain points.
- **What the playlist tells.** The playlist is where an HLS player learns that a stream holds Atmos, by the HLS rules of Dolby and Apple. So `index.m3u8` of a passed through item is a multivariant playlist, with the codec and the channels of its format (`hls_codec` and `hls_channels` in the table, `ec-3` and `16/JOC` for Atmos) and the bit rate of the file. It names one other playlist, `media.m3u8`, which lists the segments. The url of that one carries the `?start=` of its stream, as the segments do, so it is answered from the same stream, and the `?round=` of the request. No other HLS stream has a multivariant playlist.
- **What it plays without.** Crossfade on both sides (`crossfade_allowed`), DSP, room correction, volume normalization and the live DSP stage: the setting wins over all of them. The processing details report the codec of the file in and out, with nothing applied (`passthrough_output_plan`).
- **No decoded audio.** Such an item has no `AudioBuffer`: `get_audio_buffer()` prepares none when the item starts or is next, and there is no live audio analysis. Only a stream that carries the item some other way reads it decoded. The queue learns that the item is loaded from the first bytes of a run and that it was served from its last segment. The buffer of the item after it is made ready once, by the first request for a segment of its last minute.

### A Stream without a Length as HLS

A player that takes a codec only as HLS (`Delivery.HLS` without `Delivery.STREAM`, see [Players by Trait](#players-by-trait)) gets every stream without a length in that codec as a live HLS stream (`live_hls_stream.py`): the flow stream (under `/flow/.../index.m3u8`), a radio station and an item that can not declare its length (under `/single/...`), and a live source that plays on the player (under `/source/...`).

One encode runs for the stream, in fragmented MP4 as for VOD, and its fragments are listed in the playlist as they are cut. A player only ever gets a segment whose audio exists. There are no titles in the stream: FLAC in fragmented MP4 has no place for them on a Sonos speaker (only ID3 in MPEG-TS has).

- A segment is 3 seconds of audio (`LIVE_SEGMENT_SECONDS`), and in Dolby Digital Plus the 94 frames that hold them (3.008 seconds): the playlist lists each segment with the length its fragment has. A segment is listed once its audio exists, and a player asks for the playlist again only every segment length, so the encode has to run over two segments ahead of the player: short segments keep that within the head start. They also keep the delay behind the source short, and the first segment well within the 10 seconds a Sonos speaker waits for its first answer, also from a station that sends no burst.
- Two kinds. A radio station and a live source run with their source: their playlist is a window of the last minute, and a pause there is a stop. Everything else (the flow stream and an item that can not declare its length) is an EVENT playlist of every segment since the start, and waits for its player: the speaker resumes a pause in it by itself (`StreamsController.pauses_in_place`), at the segment it paused in. A Sonos speaker that resumed a pause takes a playlist that lists no new segment, once it holds every listed one, as the end of the stream: it plays out what it holds and pauses. So a player that asks for the playlist of an EVENT stream with every listed segment fetched gets it once the next one is cut.
- The first request for the playlist starts the stream, and is answered once the first segment is cut, `FIRST_SEGMENT_WAIT` at most. A request for any other part of a stream that is not there, or for a segment the stream no longer keeps, is answered with a `404`, and so is one for `media.m3u8`, which a live HLS stream does not have. A probe starts nothing.
- Pacing (see the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md)) is that of a stream without HLS: the head start of its kind (`STREAM_HEAD_START`, the flow stream that of a buffered source), rounded up to whole segments, then playback speed, by ffmpeg's readrate. An EVENT stream also runs no further than that head start past the newest segment a player asked for: while a player pauses, its encode waits, and after the pause it catches up no further than that again. A segment sent before is free to send again.
- Kept in memory: the segments of the window, or those of the 30 seconds before the newest segment a player asked for (`KEPT_BEHIND_SECONDS`): a paused player resumes at the segment it paused in, and a Sonos speaker reads about 1 MB ahead of where it plays. A stream ends when its playback session is no longer the one of its queue, or of its live source, and when no player asked anything of it for `IDLE_TIMEOUT`, which outlasts the longest pause timeout of a queue. The stream of a live source ends after `LIVE_SOURCE_IDLE_TIMEOUT` (30 seconds) without a request instead: a player that plays it asks for the playlist every segment, and one that resumes gets a new stream, so a speaker stopped from its own app or gone from the network lets the source go within that time. The stream of a live source also ends when its player is stopped (`release_live_source_streams`), as no connection ends with that stop. An encode that ends, for good or on an error, ends the playlist (`#EXT-X-ENDLIST`), and the stream keeps its segments for the player that plays them out.
- The stream holds what the request for a stream without HLS holds, for as long as it runs: the claim on its queue item, and the selection of a live source (`on_source_selected` once for the stream, not for every request of a part). It reports the item loaded and played to its end as a stream does.
- A request for the playlist of an item or a live source after a player got its end is another play of it (a queue that repeats the item, a speaker that skips back to it, or a speaker that loads the source again), which gets a new stream. So is a request for the playlist of a live source whose stream ended for want of requests: a speaker that resumes a pause from its own app selects the source again, after a pause of any length. The flow stream is kept under the item it starts with, and a player that asks for it again after it ended gets the segments it still holds. The stream of an item is kept under the item in its playback session, not under the position its stream details start at: that position moves while the item plays, with a fade into it and with the next play of an item that repeats itself.
- A live source that plays on the player gets the silence of the head start of its protocol first (`PlayerProtocol.live_stream_head_start`), as its stream without HLS does.

### A Stream Asked for as a Part of a File

Some renderers ask for every url as they ask for a file: with a `Range` request that names both ends (`bytes=0-127999`). A Cambridge Audio NP30 does, and takes a `200` without a length for a file of just those bytes: it plays a few seconds of a radio station or a live source and stops. For a player with `PlaybackQuirk.REQUIRES_CONTENT_RANGE` (see [Players by Trait](#players-by-trait)) such a request for a radio station or a live source is answered as that part of a file (`declared_length.py`). Among the DLNA renderers only the NP30 has the quirk, by its model name or its name (`DLNAPlayer.default_playback_quirks`).

- Only a request for the start of the stream is answered that way (`asked_stream_part()`): a `Range` that names both ends and starts at byte 0, or inside the header of a WAV stream, which is the same in every stream of one format. Every other request gets the answer any player gets: one without a `Range`, an open range, a suffix range, a range with a number of more than 20 digits, which names no place in a file, and a range that starts further on, which a new stream can not continue (see [A Request for a Queue Stream](#a-request-for-a-queue-stream)). The request alone decides it, before a live source is selected.
- The answer is a `206` with `Content-Range: bytes a-b/<size>` and `Content-Length: b-a+1` (`StreamPart`). The size is the one a stream without a length declares (`declared_stream_size()`, see [The Length of a Stream](#the-length-of-a-stream)), or fewer whole seconds of audio in a format in which those 12 hours pass 2 GiB (`MAX_FILE_SIZE_BYTES`): such a player counts the bytes of a file, an old one in 32 bits with a sign. A range that ends past that size ends at it.
- The header of a WAV stream declares that same size, as the header of a WAV file does: its audio is the size minus the header (`declared_wav_data_size()`) and its RIFF size follows from that. A WAV stream that is no part of a file declares no size there (0xFFFFFFFF, or zero for a player with `PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE`, see [Players by Trait](#players-by-trait)).
- Every such request gets a stream of its own: the stream of its route, which starts at what the station or the source plays now, cut to the bytes asked for. It lives and ends with its request and nothing of it is kept. It claims its queue item, selects a live source and is paced as that stream is (see [Pacing](#pacing)). There are no titles in it (no ICY framing): a part is cut by its place in the stream. Its response has the headers of that stream, without the `icy-metaint` that announces titles.
- An NP30 asks for the first 128,000 bytes, then for the whole file, and for a WAV file once more from inside its header. It plays from the last of those responses, for as long as it plays.
- A response that sent all the bytes of its part leaves its station as it is: the station is not marked as streamed to its end.
- A player that reads up to the declared size has read a whole file and asks for no more, while the station or the source goes on. The queue of a station then restarts where it plays now, only while the player still plays the queue (`restart_lost_flow_stream()`, within its limits): not after a pause or another source chosen on the device. A live source ends there, and is not selected again by itself.
- A part that ends before its last byte (the station or the source ended, a newer request took the source over, or the stream failed) closes the connection of its response: the player would wait for the bytes it was told of.

### An Item outside a Queue

`get_item_stream()` gives a provider the audio of one track, audiobook or podcast episode, for the rare case that it needs that audio itself. It is the plain audio of the item, without volume normalization, crossfade or DSP. It counts as no play and changes nothing in a queue.

- **Format**: raw PCM or one of the `ITEM_AUDIO_CODECS`, as the caller asks for it: MP3 and AAC at the bit rate of the format, WAV and FLAC without a length in their header. A caller that names no format gets `DEFAULT_ITEM_AUDIO_FORMAT`.
- **Source**: the provider mappings of the item decide where the audio can come from, so a caller that wants one exact copy passes the item with only that mapping. They are ranked as for a queue (see [Stream Source Selection](#stream-source-selection)): for the user of the queue the audio is for, else for the user of the request, else for anonymous playback. No other copy is searched for.
- **Failover**: a source that has no free stream slot, plays on a device outside Music Assistant, can not start at the position asked for or delivers nothing gives way to the next one, until there is audio. After that an error ends the stream.
- **Stream slot**: the source is read ahead by as many seconds as the buffer of a queue holds (`buffer_size`), so it gives its stream slot back long before the item is played out. An item that is longer holds the slot until the rest of it fits, or until the stream is closed. For a queue that is the slot the source keeps for it, if there is one.
- **Pace**: playback speed after a head start, see [Pacing](#pacing).

`get_item_download()` gives the same audio as fast as it can be read, for a provider that copies it, to a device that plays it offline for example. Only the user's own files may be copied, which is a guard of the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md): the audio only comes from a provider with `allow_file_download`, and an item that only a music service has is not found. It is the audio of the item and not its file: a track of a CUE sheet or an audiobook of many files comes as one stream too.

A community provider gets the audio of another provider in no other way. `get_stream_details()` and `get_audio_stream()` of a provider refuse a call from the code of another provider that comes from the community (`AudioStreamMixin`), as audio that is asked for directly goes around the stream slots and the pacing. The user's own files are the exception: a provider with `allow_file_download` may be asked directly as well. The check goes by the module that makes the call. All code runs in one process, so it stops mistakes, not intent.

### Pacing

No stream of provider audio to a player leaves the server much faster than it plays. This is a guard of the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md): Music Assistant streams audio for listening, not for collecting, so pulling a catalogue takes as long as listening to it. The [rules for providers that stream](https://contributors.music-assistant.io/providers/streaming-rules/) say the same to provider authors. The pacing is deliberate and must stay: do not loosen it to fix slow buffering. Each way a stream goes out has a mechanism of its own, with its numbers in `constants.py`:

- **A stream without a length** (an item that goes out as neither a file nor HLS, the flow stream, a live source, a live HLS stream) is paced by ffmpeg's readrate (`output_pacing_args`). It hands over a head start at once and then runs at playback speed. After a stall of the server or of the player's reads it makes up the lag at twice playback speed, never further ahead of the time since it started than its head start: a player that paused without closing the stream holds the pause on top of the head start. The head start follows the kind of source (`PacingProfile`, `STREAM_HEAD_START`): 1 second for a live source, as what a player holds ahead of it is listening delay; 5 for a radio station, which hands its audio over as it is broadcast; 10 for any other source and for the flow stream. A single buffered track that goes out with the live DSP stage is paced by the server between its two processes instead, with the same head start and pace (see [Changing the DSP while a stream plays](#changing-the-dsp-while-a-stream-plays)).
- The head start is the cushion a player holds at a start, at a track boundary and through a stall. Past it a stream goes at playback speed: a player that never stops reading (the flow stream) must not run ever further ahead, which some receivers do not survive. A live HLS stream rounds its head start up to whole segments (see [A Stream without a Length as HLS](#a-stream-without-a-length-as-hls)). The universal group and the MSX bridge pace the streams they serve with the same arguments.
- **A file** is paced by its allowance (`FileStream.burst`). Audio the file never sent goes out no further ahead than its head start (`FILE_HEAD_START`: 60 seconds, 12 for a source that hands its audio over just-in-time) plus `ALLOWANCE_RATE` (1.1) seconds for every second since its first request. Audio it sent before is free, so a player that seeks back, resumes or takes over a group gets it at once. Each encode hands over its burst and then runs at playback speed by the same readrate. See [A Track as a File](#a-track-as-a-file).
- **An HLS stream with a length** holds each request for a segment (`HlsStream.hold_seconds`); its encode has no readrate of its own. A segment never sent counts against the same allowance as a file. A segment also waits until it starts within `LEAD_CAP_SECONDS` (30 seconds) of where the player is estimated to play, so a player that asks for every listed segment at once keeps its allowance for a seek. See [A Track as HLS](#a-track-as-hls).
- **An item outside a queue** is paced by the server itself (`realtime_pcm_pacer`), as raw PCM ahead of its encoder: the head start of a file, then playback speed. A reader that fell behind catches up at twice that speed. Only the download of the user's own files is not paced. See [An Item outside a Queue](#an-item-outside-a-queue).
- **A live source** gets the readrate of its kind when its stream is encoded (above). A source that can deliver faster than it plays (librespot's pipe backend, a decoder) sets `needs_pacing` in its stream details, as it would otherwise fill every buffer behind it with audio, and a skip would lag. Raw PCM that the server reads from such a source itself (from its provider, or from its named pipe when the stream reads the format it delivers) is first handed on at its own sample rate, after half a second (`LIVE_SOURCE_INPUT_BURST`, `realtime_pcm_pacer`), to ffmpeg or straight to the stream: that is all the pacing a WAV gets that passes the PCM of the source through unchanged. Where ffmpeg decodes such a source, it reads it with `-readrate` and the same burst on its input as well, which alone holds to playback speed what the pacer does not pace: a named pipe that ffmpeg reads itself, and a compressed stream. A raw PCM consumer that keeps a reserve of its own (`PlayerProtocol.keeps_live_source_reserve`) gets no such half second, which it would keep as extra delay. A source that a sender pushes at playback pace (a receiver) leaves `needs_pacing` off: its sender holds it to playback speed already.

The usage policy also limits how many sources run at once. Every source stream of a music provider holds one of its stream slots while it runs, also the probe of its format (`MusicProvider.acquire_stream_slot`). A streaming provider has five by default (`max_concurrent_streams`), lower where its service enforces less; a local source has no limit. A stream that finds no free slot waits for one, until a timeout when its caller sets one (`ProviderStreamLimitError`). The [player queues README](../player_queues/README.md) says which buffer gives its slot up, and when a slot stays reserved for a queue.

## Audio Analysis

When a buffer starts from the beginning of an item, or anywhere in a radio station, podcast episode or audiobook (`ANALYZED_FROM_ANY_POSITION`; never for audio sources or sound effects), `audio_buffer.py` hands it to `AudioAnalysisController.start_analysis()`. Every audio analysis provider that is offered the session can accept it and reads the same retained PCM at low priority, so an item is analysed while it plays without a second fetch. Each provider reads at its own pace, so a slow provider never holds back a faster one; one that falls behind the audio the buffer keeps leaves the session alone. A provider is finalized when a buffer that started at the item's start ends cleanly with at least `ANALYSIS_MIN_COMPLETENESS_RATIO` of the item's duration read, and cancelled otherwise. Results are stored in `audio_analysis.db`. An item that has a stored result of the provider's current `analysis_version` is not analysed again, except a radio station: its audio changes over time, so it is analysed on every play and a new result replaces the stored one.

A provider declares the media types it is offered in `media_types` (tracks only by default). `_start_analysis_on_providers()` offers a session, live or background, only to the providers that declared its media type.

A provider gets the PCM of the stream, or the analysis audio when it sets `takes_analysis_audio`: mono 32-bit float at the sample rate of the stream, halved until it is no higher than 48 kHz. So 44.1 and 48 kHz audio is only mixed down (the mean of its channels) and 96 kHz audio becomes 48 kHz. There is one such format for every provider; a model that needs another sample rate resamples in its provider. The controller hands every chunk to `AudioAnalysisProvider.feed_pcm_chunk()`, which makes the analysis audio on the analysis thread pool, once per provider session. Halved audio is cut in chunks of exactly one second and arrives up to a second late; `finalize()` hands over what is still held back before the provider computes its result. Smart Fades and Sonic Analysis take the analysis audio. Loudness and AcoustID work on the PCM of the stream: loudness needs its channels.

The background scan only reads tracks of the local filesystem providers (`FILESYSTEM_PROVIDER_DOMAINS` in `music_assistant/constants.py`). On a streaming service it would pull whole tracks that nobody listens to, which the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md) rules out: a track of a streaming service is only analysed from the audio its play fetches anyway. This limit is deliberate and must stay.

The scan runs every night, and once more when an analysis worker connects (see [Analysis Workers](#analysis-workers)); only one of the two runs at a time. A scan run stops when its time budget is spent, so a large library takes several nights. A multi-channel file is decoded to the stereo mix a stereo player plays, so the scan measures what a play of the track measures. The scan walks its candidates once per run and starts with the tracks without a known artist (their only artist is `[unknown]`), as an AcoustID lookup can name them. A track a provider declines, such as one whose AcoustID lookup found no match and is still in its retry cooldown, is passed over without decoding it.

How hard the scan works is up to the `analysis_speed` setting and to whether a player streams. Playback comes first at every speed:

| | Nothing plays | A player streams |
|---|---|---|
| `slow` | Slowest pace | Slowest pace |
| `balanced` (default) | Budget of half the cores | Slowest pace |
| `fast` | No rests | Budget of a quarter of the cores |

- **Slowest pace**: a track goes on `BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR` after its previous second of audio, about four times playback speed.
- **Budget**: a track rests between its seconds of audio as long as the average processor use of the server is above the budget (`BACKGROUND_SCAN_CORE_SHARES`), but never longer than at the slowest pace. That makes it a target and not a hard limit: where the slowest pace alone uses more than the budget, the use stays above it. `ProcessorBudget` (`helpers/processor_budget.py`) measures what the server and all its child processes use. It has to: the loudness is measured in ffmpeg processes, which the limits on the Python analysis do not reach. At most a second of unused budget is kept, and a budget starts from zero when playback starts or stops, so a quiet stretch is never made up for with a burst. At most a few seconds of overuse are kept, so the scan is back at its speed soon after other work of the server ends.

The speed and the playback are looked at before each second of audio (`_pace_background_scan()`), so a player that starts in the middle of a scan slows it down right away.

The scan reads two tracks at once on a host with four or more cores, else one, and the Python analysis runs at most half as many steps at once as the host has cores, and one at a time while a player streams. A step runs on a fixed number of threads, so at `fast` a scan raises both to what it takes to use every core (`_get_steps_to_fill_cores()`). That is decided when a scan starts, and the limit on the steps is back to normal when it ends. While a player streams the extra workers start no new track, so a budget that is used up leaves the scan at the pace of the other speeds. The tracks that wait for a link of an analysis worker come on top of these: one per link.

The ffmpeg processes of the scan run at the low priority of the analysis threads (`ANALYSIS_THREAD_NICE`) at every speed. The scan starts its decoder and its providers inside `lowered_process_priority()`, which only reaches the processes started there: the ffmpeg of a stream, and that of the analysis of a stream, keep the priority of the server.

A live source (`MediaType.AUDIO_SOURCE`) has no buffer. `get_audio_source_stream()` hands its audio to `AudioAnalysisController.start_source_analysis()`, which offers it only to providers that declared `AUDIO_SOURCE`, and only when the source allows it (`AudioSource.allow_audio_analysis`, set by the plugin for a live input such as a line-in, unless the user disabled it in the settings of that input; off for what a streaming service delivers to a receiver). With no such provider nothing is started and the stream copies no audio. The session runs in realtime while the stream does and the source its session holds allows it (a plugin whose setting changes hands the session the rebuilt source with `AudioSourceSessions.refresh()`): audio is fed in one-second blocks without ever waiting, dropped beyond `LIVE_SOURCE_BACKLOG_SECONDS` while a provider falls behind, and a failure of the analysis switches it off for the rest of the stream instead of failing the stream. One worker owns the session from the providers' start to the end of the stream, and releases all of it at whatever stage it ends. Nothing of it is stored: no result, no failure, no place in the background scan.

A radio station has one session, shared by every buffer that plays it: a later buffer of the station joins it, the reader goes on with another buffer when the one it reads ends, and skips ahead when it falls behind the played audio.

A provider can report what plays in a live source or on a radio station with `AudioAnalysisProvider.report_stream_metadata()`, which `AudioAnalysisController.show_stream_metadata()` hands to the session. It returns whether the report is accepted; on False the provider stops recognising for that session. Reported metadata is display only and never stored. A recogniser returns quickly from `process_pcm_chunk` and recognises in a throttled task of its own (one sample every 30 to 60 seconds).

- **Live source**: it is shown on the source's session (`AudioSourceSessions.show_analysis_metadata()`) while the owning plugin has reported nothing itself (`AudioSourceSession.stream_metadata_reported`), and only for the stream the analysis follows. It is withdrawn when the session ends or the reporting provider leaves it.
- **Radio station**: it is kept on the station's session, never in `StreamDetails`, so the station's own metadata keeps its provenance. A report becomes due once the listener reaches the audio it came from (the reader's lead over the playback position of the buffer it reads) and is then shown on every queue whose buffer is joined. `AudioAnalysisController.shown_stream_metadata()` gives what a stream shows: the station's own metadata, or else the recognised one. The player's current media, its artwork, the ICY title Music Assistant relays and the lookup of the currently playing track (such as for the favorite button) all read it. Once the station sends metadata of its own, that wins for the rest of the session and reports are refused. The recognised title is withdrawn when the session ends, the reporting provider leaves it, or the station sends its own metadata.

### Analysis Workers

A provider that takes the analysis audio can run a session on an analysis worker: another machine that is paired with this server and opens links to it. The providers of a track share one link, so its audio is sent once. The server keeps the rest of the session: it decides what is analysed, makes the analysis audio, stores the result and records a failure. Loudness and AcoustID always run on the server.

- `analysis_link.py` is the link, with both of its ends: `AnalysisLink.accept()` for the server and `AnalysisLink.connect()` for a worker. It also holds both ends of the request to be paired (`PairRequest`).
- `analysis_workers.py` holds the paired workers and their open links (`AnalysisWorkerPool`, on the analysis controller as `worker_pool`) and the server end of the session of a track on a link (`WorkerConnection`).
- `analysis_pairing.py` holds the pair requests that wait for an approval (`PairRequests`, on the pool as `pair_requests`).
- `analysis_worker_settings.py` makes the lines of the workers in the settings of the streams controller.
- `analysis_worker_mode.py` is what a Music Assistant runs as a worker (`AnalysisWorker`): it loads the providers, keeps the links open and runs the session of each.
- `analysis_worker_servers.py` finds the servers on the network of a worker (`ServerFinder`) and checks that an address is a server (`server_at()`).
- `analysis_worker_page.py` serves the page of a worker (`AnalysisWorkerPage`), on which it is paired with a server.
- `AudioAnalysisProvider` chooses between a worker and the server when a session starts, for every provider alike.

**The link.** A worker opens a WebSocket to `LINK_PATH` on the web port of the server. The route asks for no sign-in: a worker has no user, and proves that it holds the key it was paired with. It sends its id in clear and starts a Noise handshake (`Noise_NNpsk0_25519_ChaChaPoly_SHA256`) with that key as the pre-shared key. An id that is not paired and a wrong key fail the handshake the same way, and the server closes the WebSocket (`CLOSE_NOT_PAIRED`). Nothing else is read before the handshake is done, and every message after it is encrypted. A Noise message holds at most 65,535 bytes and a second of analysis audio is up to 192,000, so a message is split over as many WebSocket frames as it needs and joined at the other end.

**A session.** A link carries the session of one track, for every provider the worker runs for it, and is not used again. So a worker keeps as many links open as it analyses tracks at once.

| Message | From | Holds |
|---|---|---|
| hello | worker | The protocol number (`LINK_PROTOCOL`) and the `analysis_version` of every provider it runs |
| start | server | The sample rate, the duration and the providers of the session, each with the values of its `analysis_settings` |
| audio | server | A chunk of analysis audio |
| end | server | Nothing: the audio is complete |
| result or error | worker | One per provider of the start message, with its domain: the analysis, or the reason it failed and when a retry is allowed |

A hello with another protocol number is refused with a reason the worker can show (`CLOSE_UNSUPPORTED_PROTOCOL`). After its hello a link waits in the pool. The analysis controller offers a session to every provider before its first audio, and each `AudioAnalysisProvider.start_analysis()` asks the pool for a link (`take()`). The first provider that a worker runs at the `analysis_version` of the server takes an idle link for the track, and the providers after it join that link. A result of another version would be stored under the wrong one, so a provider that the worker of the track does not run at that version gets no link: a track is on one worker. Without a matching idle link a provider gets none either. A provider without a link runs on the server, or is declined when it does not analyse there or when the background scan keeps its track for a worker (see below). A provider stays where it started. `connections_of()` shows what the links of a worker run.

`WorkerConnection` owns the stream of the track. The start message goes out with the first audio and lists the providers that joined; none can join after it, and a track that starts a session again while its last one waits for answers gets a fresh link. Every provider feeds every chunk at its own pace, as the controller hands it out. The connection makes the analysis audio of a chunk the first time it is fed and sends it once, in order. The end message follows when the first provider without an answer finalizes.

A worker answers per provider, and may answer before the end of the audio. That provider is finalized at its next chunk, while the audio goes on for the others. The same code stores the result, or records the error with its reason and retry time, as for a local session. The link is done once every provider has its answer. From the moment the server starts to send the end of the audio, a worker has `LINK_ANSWER_SECONDS` to take it and to answer, or the length of the audio when that is longer; the server does not wait on another machine without an end, so a link that is late is closed.

A send returns once the worker has room for the audio, so a slow worker slows down its own track only and a stuck one runs into `CHUNK_HANG_GUARD_SECONDS`. A chunk that is not sent whole, because that guard cancelled it or the link failed, leaves a broken stream and ends the link. A link that ends early, is lost or is closed for being late ends its providers without a result and without a failure, so the track is analysed on a later play or scan. A provider that is cancelled or aborted, or that unloads, leaves the session: before the start message it is left out of it, after it its answer is dropped. There is no cancel message: the link closes when no provider waits any more, which ends the work on the worker. Both ends ping (`LINK_HEARTBEAT_SECONDS`), so the links of a worker that is gone are dropped within a minute. An end answers a ping only while it reads its link, so a worker keeps reading while it computes.

**The background scan.** A track that plays takes a link that is idle at that moment, and is analysed on the server otherwise. The scan has another rule, as what the server analyses itself next to a worker slows the scan down more than it adds. In the scan, a provider that a connected worker runs at the `analysis_version` of the server is left to that worker. Its tracks wait for a link: `AnalysisWorkerPool.reserve()` returns one as soon as it is free and keeps it for the track until its providers join it. So the scan has one such track underway for every link, next to the tracks it analyses on the server. It takes a link the moment that link is free, so a track that starts to play during a scan rarely finds one: a server that analyses itself analyses that track itself, and one that cannot leaves it to a later play, or to the scan when it is a local file. No link is held back for playback: on a server that cannot analyse, a track that plays holds its link for most of its length, so on a worker with two links the scan would stand still for as long as music plays. The other providers of such a track, such as Loudness, run on the server on the same decoded audio. The `analysis_speed` setting paces these tracks like every other track of the scan.

A worker is connected from its first link until it has had no link for `WORKER_GONE_SECONDS`: it opens a new link after every track. Once no connected worker runs a provider, the scan analyses for it on the server, or leaves it out on a server that cannot (see below). A worker that connects during a scan gets the tracks that are left, for the providers that scan started with; a scan for all it runs follows (see below).

A scan for the workers (`_run_worker_scan()`) is asked for from both sides of the match between a worker and the server. The pool asks whenever the connected workers start to run a provider that none of them ran: a worker connects, or has loaded another provider and opens its links again with a hello that lists it. The link a worker opens for its next track asks for nothing, and neither does a second worker that runs the same. The server asks when it loads a provider that a connected worker runs (`on_provider_loaded()`): a worker that connects before the server has the provider, such as after a restart of the server or when the provider is added after the pairing, finds nothing to scan for at its own request. The scan starts `WORKER_SCAN_SETTLE_SECONDS` after the last request, so providers that load one after the other, on a worker or on the server, get one scan for all of them where it can. While another scan runs, the start is put off by the same time again and again, so the scan for the workers follows the one that runs. That scan is only for the providers a connected worker runs and analyses nothing on the server. It ends when its tracks are done, its time budget is spent or no worker is connected any more. Only one scan runs at a time. A nightly scan that is due while a scan for the workers runs takes over: the running scan starts no new track, and the nightly scan, which does all of its work too, starts when its tracks are done.

**A server that cannot analyse.** A provider with hardware requirements checks them with `host_can_analyse()` when it loads. On a host that fails the check it still loads when at least one worker is paired, with `AudioAnalysisProvider.analyses_locally` off. Without a paired worker the provider fails to load with the hardware error. What counts is that a worker is paired, not that it is connected: what a worker runs is only known while it has a link open.

- A session of such a provider runs on a worker, like that of any other provider. One that finds no link (no worker connected, all links in use, another `analysis_version`) is declined before any model is loaded and without a failure, so the track is analysed on a later play or scan that does find one.
- The background scan is for such a provider only while a connected worker runs it. Without one, a server on which no provider analyses scans nothing.
- Sonic Analysis and Smart Fades check in their `setup()`, before their provider module and the model libraries are imported. Where the check fails, `setup()` returns a subclass of `RemoteOnlyAnalysisProvider`, the provider of the core that only has sessions on a worker. That subclass carries what a session and its result depend on (the `analysis_version`, and for Sonic Analysis the setting a worker analyses with), which both classes read from the `constants.py` of the provider. So results are stored under the same domain and version whichever class made them, and a setting that changes the result can be set on either.
- Such a provider is loaded and available, so what reads its results works as on any server: smart crossfade and smart shuffle use the analysis while the audio buffer is larger than minimal (`StreamsController.smart_fades_use_analysis`), the visualizer gets its beats and Sonic Similarity the tempo and key. Only what needs the models on the server itself does not: while Sonic Analysis does not analyse here, Sonic Similarity hides its free-text search and treats it as switched off.
- The settings of the provider show a note in place of its hardware warning (`worker_only_config_entry()`, one text for every provider). Smart Fades adds a second note while smart crossfade does not use the analysis.
- The check runs when the provider loads. A provider that loaded this way stays loaded when the last worker is removed, and declines every session; at the next start it fails with the hardware error.

**What a worker gets.** These limits follow from the [usage policy](https://github.com/music-assistant/.github/blob/main/USAGE_POLICY.md) and must stay:

- Only analysis audio leaves the server: mono and never above 48 kHz. Never the PCM a player gets.
- Nothing that names the track: no item id, name, artist, uri, provider or address. The start message is all a worker is told.
- The server pushes. A worker cannot ask for anything: the only messages it sends after its hello are the answers of its session, and any other message ends its link.
- Only a paired worker gets audio, and only after the handshake.

**A Music Assistant as a worker.** The flag `--analysis-worker`, or the environment variable `MASS_ANALYSIS_WORKER`, starts a worker in place of a server (`MusicAssistant.start_analysis_worker()`, stopped by `stop_analysis_worker()`). `--analysis-worker-port` and `--analysis-worker-bind-ip`, or `MASS_ANALYSIS_WORKER_PORT` and `MASS_ANALYSIS_WORKER_BIND_IP`, choose where its page listens. A worker has no library, players, queues or API, and announces nothing. It starts what the analysis providers need, and the one page it is paired on, and no more:

- Its own settings and cache, in a folder `analysis_worker` inside the data and the cache folder, so a worker and a server on the same folders never read each other's files.
- The zeroconf instance, to find the servers on the network. Nothing is registered on it.
- A streams controller that is constructed and never set up. The providers reach the analysis controller through it, for the inference runtime and the analysis threads (`ensure_inference_runtime_configured()`); it serves no stream and opens no database.
- `AnalysisWorker`, which does the analysis and the pairing.
- `AnalysisWorkerPage`, the page of the worker.

`AnalysisWorker` loads every audio analysis provider with its default settings, each in a task of its own (`MusicAssistant.load_worker_provider()`, which creates the instance with the same steps as a server). A provider that does not take the analysis audio is left out before its async init, and one this machine cannot run is left out as well. Any other failure is tried again with the waits of a provider on a server. A worker runs a session with `AudioAnalysisProvider.analyse()`: it takes the audio and the values of the `analysis_settings` from the start message, returns the result or raises the failure, and stores and records nothing. The audio of a session is in memory only.

The worker keeps a link open for every track it analyses at once: one per two cores, `MAX_SESSIONS` at most. The hello of a link lists the providers that are loaded then, so a provider that loads later closes the links that wait and opens them again. A link that got a track is replaced by a new one when its session ends.

One task reads the link of a track from its start to its end. It hands every chunk to a queue per provider. A track of up to ten minutes is read without a stop whatever its providers do, so the worker answers pings while they work. Past that a provider that is behind holds up the read, which makes the server wait with its audio, and a hold longer than the pong window ends the link: the track is then analysed on a later play or scan. After the end of the audio the task reads on, which answers the pings while the providers compute, until the server closes the link. Each provider sends its own answer as soon as it has one. When the link ends, the work on its track is cancelled. The models of the providers are unloaded once no track was analysed for `MODEL_IDLE_UNLOAD_SECONDS`.

A link that cannot be opened, or that the server ends while it waits for a track, is opened again after a wait that doubles with every failure in a row, from a second up to a minute. Links that end together count as one failure. A server that does not know the worker (`CLOSE_NOT_PAIRED`) never will, so the worker drops its pairing and stops. A server that speaks another protocol (`CLOSE_UNSUPPORTED_PROTOCOL`) may after an update, so the worker keeps its pairing, asks once a minute and keeps the reason (`AnalysisWorker.link_problem`).

A server can get another address. When a link cannot be opened at the address of the pairing and the server answered nothing there, the worker looks for the id of its server among the servers that announce themselves (`ServerFinder.with_id()`) and tries the address it finds. A link that opens there proves with its handshake that it is the server, and only then the new address is written to the pairing. A failure at an announced address counts for nothing: what a worker is told at the address it was paired at decides, so a machine that announces the id of a server cannot unpair its worker.

The pairing of a worker is one record in its settings (`ServerPairing`): the id and the address of the server, the id the worker is paired under and its key, encrypted like a `SECURE_STRING` value. `store_pairing()` writes it and `drop_pairing()` removes it, both without the delay of a config change.

**Pairing from the worker.** `AnalysisWorker.request_pairing()` takes the address of a server and a name. It first asks the open `/info` of that address (`server_at()`): what does not answer there as a Music Assistant server, with an id and a version, gets no pair request. The name and the version of the answer are for the page. The id that is stored comes from the approval, which the code protects, and not from `/info`. Then it opens the request (`PairRequest.open()`) and waits for its outcome in a task. `pair_attempt` holds the last request: its code while it waits, and how it ended (approved, refused, expired, or failed with the reason). An approval ends in `store_pairing()`.

A worker sends a pair request only when it is asked to, one at a time, and never again by itself: the server takes few of them. `cancel_pair_request()` closes the request that waits, which removes it at the server. `can_pair` tells whether a request may be sent: not while one waits, and not while the worker has a link to its server. A worker that analyses for a server is unpaired in the settings of that server, which makes it drop its pairing. A worker that is paired but has no link can send a new request, so a server that is gone for good never keeps a worker; an approval then takes the place of the old pairing.

**The page of a worker.** `AnalysisWorkerPage` serves one page (`helpers/resources/analysis_worker.html`) with the stylesheet and the logo of the server's own pages, and loads nothing from elsewhere. It listens on port 8095 of every address of its machine, as the web port of a server does, unless the start options of the worker name another port or address: a worker has no settings screen, so where its page listens is chosen at its start. A worker whose port is in use, or whose machine does not have the chosen address, ends its start with a line that says so and names the option. The page never listens wider than asked: it asks the `Webserver` helper not to fall back to every address (`require_bind_ip`), as it has no sign-in. The page has no sign-in, as a worker has no users. All it can do is send a pair request, which pairs nothing until it is approved on the server it was sent to. That server need not be the user's: whoever can reach the page of a worker without a link can pair it with a server of their own and let it analyse for them. Nothing of the user's server or music is within reach that way.

| Route | Does |
|---|---|
| `GET /` | The page |
| `GET /status` | What the page shows, as JSON |
| `POST /pair` | Sends a pair request to the server and under the name of its body |
| `POST /cancel` | Takes the waiting pair request back |

The page asks `/status` every two seconds and shows one of three views: the form that sends a pair request (the servers found, a field for an address, a name that is the hostname until the user changes it), the code of the request that waits with where to approve it, or the server the worker is paired with, under the name it announces when that is known. A paired worker without a link says so, with why it has none, and shows the form under it to pair again. That reason is in plain words: the error behind it is in the log of the worker. When the worker refuses what the page asked, the page shows the text of its answer. The status holds the providers that run with their `analysis_version`, why one that a worker could run does not run on this machine, and two counts: the tracks in progress and the tracks analysed since the worker started, which are not stored. It holds nothing else of a track, and never the key.

A route that changes something refuses a request whose `Origin` is not the address the page was asked at, and takes a JSON body only, which a form cannot send. That stops a request across sites: a page of another site in the browser of the user cannot make the worker send a pair request. It does not stop a page that reaches the worker under a host name of its own. The page itself is served with a content security policy that lets it talk to its own worker only and keeps it out of a frame.

**Paired workers.** A worker is stored as a record of its id, its name, its key and the time it was paired, in a list next to the config values of the streams controller (`core/streams/analysis_workers`). The key is encrypted like a `SECURE_STRING` value. `AnalysisWorkerPool.add_worker()` makes the record and its key, and `remove_worker()` also closes the links of the worker. Pairing an id again gives it a new key and closes the links it opened with the old one. Both save the list without the delay of a config change: a crash in that delay would lose a pairing, or bring back a worker that was removed.

**Pairing.** A worker asks to be paired over a WebSocket to `PAIR_PATH`, a second route on the web port that asks for no sign-in either. It starts a Noise handshake without a key (`Noise_NN_25519_ChaChaPoly_SHA256`). Every message after it is encrypted, but the handshake does not tell an end who the other is: a machine between the two can run one handshake with the worker and one with the server. So both ends derive a code of six digits from their handshake and show it, the worker on its own page and the server in its settings, and the user approves a request only when the two are the same. A machine in the middle holds two handshakes, and so two codes.

| Message | From | Holds |
|---|---|---|
| hello | worker | The protocol number (`LINK_PROTOCOL`), a new random id, the name of the worker and a commitment to its random value |
| challenge | server | The random value of the server |
| reveal | worker | The random value of the worker |
| pairing | server | After an approval: the key of the worker and the id of the server |

Six digits are few enough to aim for, so neither end may be able to choose them. The code is a hash of the handshake and of 32 random bytes of each end. The worker first sends a commitment, a hash of its bytes, and reveals them only once it has those of the server. The server checks the reveal against the commitment. So the server answers without knowing the value of the worker, and the worker is bound to its value before it sees that of the server. The commitment holds the handshake as well, which keeps a peer from passing it on in a handshake of its own. What is left to a peer in the middle is one chance in a million per request.

**Pending requests.** A request lives in memory only, from the moment both ends hold the code until it is approved, rejected or gone. `MAX_PENDING_REQUESTS` wait at most, each for `PAIR_REQUEST_SECONDS`, after which it is closed (`CLOSE_PAIRING_EXPIRED`). A request beyond that is refused before its handshake, with a reason the worker can show (`CLOSE_TOO_MANY_PAIR_REQUESTS`); a request that waits is never pushed out by a new one. A request whose connection closes is gone at once, and a worker has nothing to say while it waits: a message of it ends the request.

Whoever reaches the web port can ask, so a request is kept cheap and small. The exchange up to the code has the one deadline of a handshake. The id is 32 hex digits, made anew by the worker for every request, and an id that is paired or already waits is refused: a request never takes the place of a worker or of another request. The name is shown to the user, so its control characters are taken out and it is cut to 64 characters. The server takes `MAX_RECENT_REQUESTS` requests per `PAIR_REQUEST_SECONDS`, whether they complete or not. Each is a key exchange for an unknown peer, and a peer in the middle that can retry a million times finds a matching code.

**Approval.** `PairRequests.approve()` pairs the worker with `add_worker()` and sends its key and the id of the server (`mass.server_id`) over the request, which is still open, and closes it. When the key cannot be sent, because the request is closed or the worker does not take it in time, the worker is unpaired again. A worker that drops off the network at that very moment can stay behind as a paired worker that never connects, which the user removes. `reject()` closes the request with a reason (`CLOSE_PAIRING_REJECTED`). At the worker, `PairRequest.open()` returns with the code to show and `outcome()` with the key and the server id, or raises with the reason of the server.

A worker is paired only by an approval. A pair request gives a peer nothing but the code, the outcome and, after an approval, its key and the id of the server.

**In the settings.** The settings of the streams controller show, with the other settings of the audio analysis, a line for every pending request (its name and code, with a button to approve and one to reject it) and for every paired worker (its name and state, with a button to remove it). The state is what its links tell: connected, analyzing, not connected, or that the worker needs an update because it runs a provider at another `analysis_version` than the server. The lines are labels and actions that are made per worker (`worker_config_entries()`) and never stored: the key of each ends in the id of its worker. An action answers with the settings as they are after it. The settings are read when the page opens, so a request that comes in later shows once the page is opened again. A label is read as Markdown, so the name of a worker is escaped in it.

### Loudness Measurement
- Produced by the `loudness_analysis` provider (`providers/loudness_analysis/`): FFmpeg `ebur128` over up to 10 minutes of PCM
- An item is measured while it plays unless its music provider supplied its loudness or volume normalization does not apply to it (`StreamsAudio.volume_normalization_applies()`): switched off for the queue, the Disabled method, or a source that levels the audio itself. Under Measured loudness an item without a value plays unadjusted and is measured, so its next play uses the value. The same holds for a track played as part of an album without a value, so the album gets one
- Stored as soon as 10 minutes are measured, or when an item played from its start ends cleanly. An episode or audiobook started anywhere else is stored only once 10 minutes are measured: any 10 minutes of spoken word or a station tell its loudness about as well as the whole
- A radio station is measured again on every play, and each 10-minute measurement replaces the stored one: what a station sends changes from day to day
- A ReplayGain tag (`write_replaygain_tags`) is written only once a play has read the file to its end. A long file whose play is stopped or seeked away after the measurement was stored keeps its measurement but gets no tag, as a stored measurement is not taken again
- Result stored for future volume normalization

### Related Loudness
- `audio_analysis.db` also records which items a played item belongs to (`AA_TABLE_RELATIONS`), keyed like its analysis rows: every item to its provider and its media type (both per media type), a track also to its album and artists, a podcast episode to its podcast. `StreamsAudio.get_stream_details()` hands each played item to `AudioAnalysisController.record_related_items()`, which writes in a task of its own so a stream start never waits for it or fails on it. The relations come from the queue item's media item only, never from a provider call
- A related item keeps the namespace it is played under: a library album or artist by its library id, a provider item by the provider key analysis rows use. The same item played both ways gives two relations that do not meet
- `get_related_loudness()` estimates the loudness of an item without a value of its own from the values of related items, first that fits: for a radio station its own value from an earlier play, the other tracks of its album, the tracks of its artists, the other episodes of its podcast, the other items of its provider, all other items of its media type. The last two need `RELATED_LOUDNESS_MIN_MEASUREMENTS` items. Per related item the value from tags or the provider wins over the measured one, as in playback
- The analysis database has one connection, so a lookup that runs before the first audio of a stream must stay small, and nothing scans the analysis table for it. A station's own value is read from its analysis rows by their unique index; every other basis is the same query: a walk of at most `RELATED_LOUDNESS_MAX_RELATIONS` relation rows on the relations index, each probed into the analysis rows by their unique index, stopping at `RELATED_LOUDNESS_MAX_ROWS` values. An estimate is the mean of that sample
- Only relations are stored, never sums or means: the estimate joins them with the analysis rows, so a replaced or deleted measurement needs no bookkeeping. `delete_audio_analysis()` removes the item's relations with its rows
- Items measured before their relations were recorded get their provider and media type relations once, from `seed_related_loudness()` in the background after the database opens. It reads only the unique index of the analysis table and marks itself done in the analysis settings table (`RELATED_LOUDNESS_SEEDED_KEY`); a seed that fails is logged and runs again at the next start

### Volume Normalization
- The method is set per media type (`volume_normalization_tracks`, which podcast episodes and audiobooks follow too, and `volume_normalization_radio`); a queue can switch normalization off. `get_normalization_mode()` resolves it per stream to the mode that is applied
- Automatic (`fallback_dynamic`, the default) plays an item with a loudness value of its own (measured, from tags or from its provider) at the gain that value asks for, like Measured loudness (`MEASUREMENT_ONLY`). An item without one plays at a single gain chosen before its first sample (`DYNAMIC`): from a measurement that finished ahead in the buffer, else from `get_related_loudness()` for the copy of the item that supplies the audio (looked up while the buffer gets ready, and waited for at most `LOUDNESS_ESTIMATE_WAIT_SECONDS` after that, so a busy analysis database never holds up the first audio), else at the configured fixed gain of its media type
- Under Automatic a radio station counts as an item without a value of its own: what an earlier play measured is not put in its stream details but is its first estimate, so the station plays at a gain from it and the measurement of this play can correct that. Measured loudness and Fallback fixed gain apply a station's stored value as its own
- That gain is an `ItemGain` (`item_gain.py`): a function of the position in the item, kept in `ItemGains` keyed on the item's stream details. Every stream of the item gets the same gain at the same position: a seek, a resume, another reader of the same item, a part of a file read again, the fade into a track and its own audio after the fade. It ends with the stream details: when they are replaced (expired, or another copy of the item chosen), the next stream chooses a gain again, from what is known by then. A station's rolling buffer counts positions from its own start, so a new one plays on at the gain the station reached
- The gain may get one slow correction while the item plays (`NORMALIZATION_CORRECTION_RATE_DB` per second), always from the first second no reader has had yet, so audio once sent never changes: either way once the whole item (or its first 10 minutes; for an episode or audiobook resumed anywhere, any 10 minutes, which tell spoken word about as well as the whole) is measured; for music down only, once a minute of it measures more than `NORMALIZATION_CORRECTION_MIN_DB` louder than the estimate (a running measurement reads low early on and would turn quiet intros up); for a station, an episode or an audiobook either way after 45 seconds beyond that margin. The running value comes from the loudness provider (`AudioAnalysisProvider.running_loudness()`), read from ebur128's frame log, of which only the latest value is kept. A correction goes to the gain the measurement asks for, up or down. A correction that would change nothing does not use up the one correction
- `GainStage` applies the gain to each whole second it reads from the buffer, before a seek trims it, and hands 32-bit float PCM on to the filters. It is checked for a correction before each second. An item with a loudness value of its own and a track of an album keep the static `volume=` filter
- Fixed gain and the fallback of Fallback fixed gain read `volume_normalization_fixed_gain_radio` for radio and `volume_normalization_fixed_gain_tracks` for everything else
- A track played as part of an album (`StreamDetails.prefer_album_loudness`, set by the queue: played from an album, not picked by a mix, not repeated on its own) plays at the loudness of the whole album (`loudness_album`) once that is known: under every method but Disabled and Fixed gain that value is its measurement, also when the track has no value of its own. It comes from tags or the music provider, or else from the stored values of the tracks the queue plays of the album: the run of queue items around the track that play as part of the same album (a mixed-in item or another album ends it, an album enqueued twice in a row counts once), so the lookup makes no call to the music provider. `AudioAnalysisController.get_album_loudness()` reads their values in a few batched queries on the unique index, per track the value from tags or the provider over the measured one, and `album_loudness_from_tracks()` takes their mean energy weighted by duration. That comes within about 0.1 dB (median) of a measurement of the whole album, where a plain mean of the values can be several dB off. It needs tracks with a value covering `ALBUM_LOUDNESS_MIN_COVERAGE` (90%) of the playing time of that run, so an unplayable track, an interlude too short to measure or a silent hidden track does not keep the album from ever getting a value
- That album value is worked out at each track start and never stored, so a new or deleted measurement needs no bookkeeping. It is looked up only when it would set the gain (not when normalization is off, under Disabled or Fixed gain, nor for an item that keeps the gain it started with), while the buffer gets ready, and waited for at most `LOUDNESS_ESTIMATE_WAIT_SECONDS` together with the estimate after that; a late or failed lookup plays the track as if the album had no value
- Until the album has a value, every method sets the gain of all of its tracks the same way, also of a track that has a value of its own, so the album keeps its balance: Automatic from one estimated gain, which each track limits by its own channel count, Measured loudness unadjusted, and Fallback fixed gain at the fixed gain
- That estimated gain comes from what is known when the first of its tracks starts: the other tracks of the album, else the track's own value, else other related audio, else the fixed gain. Every other track of the run takes it over from a track that has it (`StreamsAudio._get_album_run_gain()`), in whatever order they play, unless the target loudness was changed in between. It is never corrected, and an estimate never plays an album louder than it is mastered: a correction would move the level within the album, and without one a quiet intro would make the whole album far too loud. The limit is therefore 0 dB for a mono or stereo track, and for a multi-channel track what the fold to its stereo mix turned it down by (7.66 dB for 5.1), as the gain is that of the stereo mix. What the run hands on is the estimate before that limit (`ItemGain.estimate`), and each track applies its own: in an album of stereo and 5.1 tracks every 5.1 track gets the same gain, whatever plays in between
- A run plays on as it started: a track whose previous item in the run started playing without the album's value (`StreamsAudio` notes each album item whose stream starts, by its stream details) plays without it too, without reading the stored values. So the first play of an album, whose tracks are measured while it plays, does not switch to the album's value for its last tracks; the next play of the album, or its first track again (repeat), gets the value. An item skipped before it started does not count
- Of an item of more than two channels, the loudness from tags or its provider is that of the audio in its own layout, and the measured one that of its stereo mix. The gain follows from the loudness of the stereo mix, so a value of the provider is brought to that first, by the one rule of `stereo_mix_loudness()`, for the item itself, for the album value of its provider and for each track an album value is worked out from. A ReplayGain tag written from a measurement holds the loudness of the layout. A value of the provider that equals the stored measurement of the item holds that measurement, and so is one of the stereo mix
- The fold to that stereo mix turns every channel down so that it can not clip: 7.66 dB for 5.1 and 9.89 dB for 7.1 (`get_fold_scale()`). A stream that plays such an item in 5.1 or 7.1 does not fold it to stereo, so a gain that follows from a loudness or an estimate of it is lowered there by the scale of that fold, less the scale of the folds the audio did pass on its way (5.24 dB for a 7.1 item in a 5.1 stream, `StreamsAudio._unfolded_level_offset()`). A continuous stream that is built in the layout of a multi-channel player counts the fold into that layout too: a 5.1 item is lowered by 3.01 dB for a 3.0 or 4.0 set, which mixes some channels into the ones it has. That includes a continuous stream that a protocol pulls in more than two channels. It is an offset of the stream: the stored values, the estimates and the `ItemGain` that other streams of the item share stay those of the stereo mix. The limiter and the gain that is reported follow the gain with the offset. Fixed gain, and Measured loudness without a value, do not follow from a loudness and have none
- An item that a protocol pulls by itself (`StreamsController.get_stream()`) has no offset in the stream, as the protocol makes the stereo mix of its stereo players from the same audio. It asks for the offset with `StreamsAudio.pulled_level_offset()` and applies it to what its players with a layout play (see the Sendspin provider README)
- A positive gain is followed by a limiter (`NORMALIZATION_LIMITER_CEILING_DB`), and so is every stream of an item whose gain can still be corrected upwards (one on an estimate that does not play as part of an album); unless the player's DSP runs and owns the limiting. The limiter leaves audio under its ceiling untouched

**Known limits:**

- Two queues that play the same unmeasured item at the same time share one analysis, whose final value reaches the stream details of only one of them; the other gets no correction from it
- The step between the loudness of a layout and that of its stereo mix is taken as the scale of the fold alone. The real difference depends on what the channels hold and is not corrected
- A tag that holds the loudness of the stereo mix is recognised only while the measurement it was written from is stored. Without it (refreshing a track deletes it) the tag counts as that of the layout, and a 5.1 file plays 7.66 dB too loud, a 7.1 file 9.89 dB
- An album value worked out from the tracks keeps the balance of their stereo mixes, so of an album that mixes stereo and 5.1 or 7.1 tracks the latter play lower by the scale of their fold. An album value from tags or the provider keeps the balance of the audio as it is
- The channel count of a track an album value is worked out from is that of its provider mapping. A source that does not tell it there (Plex) counts as stereo, so its own values for 5.1 or 7.1 are taken as they are
- An estimate from related items takes their values as they are stored, also those a provider supplied for 5.1 or 7.1
- An item that a protocol pulls by itself is limited at the gain of its stereo mix, ahead of the offset. Where that gain is positive, its loud peaks are limited more on a Sendspin member with a layout than in a 5.1 or 7.1 stream of another protocol
- A crossfade between two items that are pulled one by one plays at the offset of the first. Where the two differ (a quad and a 5.1 item, or items of which only one has a gain that follows from a loudness) the level on a Sendspin member with a layout steps by the difference, up to 7.66 dB in 5.1 and 9.89 dB in 7.1, where the audio of the second item goes on after the crossfade. In a continuous stream each item has its own offset, also in the crossfade
- An item on an estimate, other than a track of an album, always plays through the limiter, so on such a play its peaks above the ceiling are limited also when its gain ends between -2 and 0 dB

### Smart Fades Analysis
- Produced by the `smart_fades` audio analysis provider (`providers/smart_fades/`), for music tracks only (`MediaType.TRACK`): live through `AudioAnalysisController.start_analysis()` while a track streams, and by the background scan for local files
- Stores the whole track's beats, downbeats, BPM, meter, key, RMS energy, four band RMS envelopes (`band_rms_*`) and FireRed vocal activity in `audio_analysis.db`; the provider's README describes the models
- The mixer reads both rows with `get_audio_analysis()` at `SMART_FADES_ANALYSIS_DOMAIN` priority

## Smart Fades

Smart fades mix the outgoing track's held-back tail with the incoming track's head in one ffmpeg process, in both flow mode (continuous stream) and per-item mode (gapless playback). A source that hands its audio over just-in-time (`StreamDetails.is_realtime`) holds that tail back out of what it banks ahead of playback, and the head start of the player comes out of the same bank: at the first track changes of a session on such a source there is less than the fade window left to hold back, or nothing, and the fade is shorter or left out. A player that reads far ahead of play time leaves the source room for that tail by reading ahead of it a little at first (the Sendspin provider does). `SmartFadesMixer.build()` picks the fade for each boundary from the crossfade mode:

- `SMART_CROSSFADE`: `SmartCrossFade` plans the transition with `SmartCrossFadePlanner` and renders it with `TransitionRenderer`; `FittedCrossFade` takes over where it can not, and plays every transition on a server that does not use the analysis. In radio style every transition is an `EndingFade`, with the `FittedCrossFade` for a track without a usable ending
- `STANDARD_CROSSFADE`: `StandardCrossFade`, a fixed-length overlap after stripping trailing silence
- `VOICE_OVER`: `VoiceOverFade`, a declared transition that plays as declared and is never planned

The crossfade mode of a queue comes from `StreamsController.get_crossfade_mode()`: disabled while crossfade is off for the queue, else the queue's own `crossfade_mode` setting or the global one it follows. Smart crossfade can be chosen on every server. It is the default only where it uses the analysis of the tracks. The mode is read again for every item, so a change needs no new session. The flow stream reads it when it starts an item and fades into that item in the new mode, with the tail it held back under the old one (none when crossfade was off, so that fade is left out). The stream of a single item reads it when the item is requested and fades out of that item in that mode, so a change made while a track plays leaves the fade out of that track as it was. Saving a queue's own mode restarts the playback of that queue.

Smart crossfade uses the analysis (`StreamsController.smart_fades_use_analysis`) while the smart fades analysis provider is loaded and the audio buffer is larger than minimal. The `smart_crossfade_style` setting, which a queue has of its own or follows from the global one like the mode, picks between two styles on every server. Automatic plans the transitions where the analysis is used, and fits a crossfade to both tracks elsewhere. Radio follows the ending of every track (`StreamsController.plays_radio_style()`).

`StreamsController.plans_smart_fades()` tells per queue whether its smart crossfades are planned. It is read where the mode is, once for an item of a flow stream or the stream of a single item, and handed on from there, so the held-back tail, the declared length and the fade of an item's stream belong together. That decides how much of a track is held back for the fade:

- Planned up to 45 seconds (`SMART_CROSSFADE_DURATION`), the room the planner chooses its transitions in.
- Not planned up to 25 seconds (`UNPLANNED_TAIL_DURATION`). Hardly any track drops earlier than that before its end, and where one does the next track starts later than it would with a longer tail, never in the middle of the music. The queue does not order its tracks by the analysis, and only the radio style looks one up: that of the outgoing track, for its last sung word.

The minimal buffer holds 60 seconds, of which it keeps 12 behind the playback position. A source that is ahead of the player fills it, so once such a source has delivered the whole track there are 36 to 48 seconds left to play: a tail of 45 seconds does not fit, while one of 25 seconds leaves the player at least 11 seconds of the track before it. With a source that is not that far ahead, or audio that takes more memory than the buffer has for 60 seconds of it, the tail is what is left to hold back, as with any buffer size. The planner does work with a shorter tail, but finds fewer and shorter blends in it, so it is left out there and smart crossfade only listens to how a track ends and the next one starts.

A flow stream reads the next track ahead while it holds the tail back, so that it has the start of it in hand when the fade begins. The fade needs that start to be in the buffer of the track still. So the read ahead waits once it has read as much as the buffer keeps behind the playback position (12 seconds in a buffer of 60 seconds), until the track plays. The rest of the overlap then comes from the buffer. A track in a buffer that is not seekable is not read ahead, as that buffer hands out each second once.

An item that declares a tail overlap (`StreamDetails.tail_overlap`) plays it as `VOICE_OVER` into the item it was planned against, whatever the queue's crossfade setting: on the flow stream, and per item on a player that plays gapless and gets its next item ahead of time, where the incoming item's request takes the smart fade stream to pick the mix up. A plugin about to queue such items asks for the queue's boundaries to be mixed with `set_boundary_mix_required`, so that a flow stream blends its items from its start. That leaves the playback method alone: a player that does not mix item boundaries plays such an item whole, without the overlap.

A planned smart crossfade falls back to the fitted crossfade when a track has no analysis row with BPM and beats, when the held-back tail falls silent within its first 8 seconds, when no candidate fits, or when the build fails. If the planned cue leaves no complete sample to mix in the buffered head, the renderer also requests this fallback before playback of the transition starts.

The fitted crossfade (`FittedCrossFade`, placed by `fit_crossfade()`) needs no analysis row. It is a standard crossfade of 8 seconds at the end of the outgoing track, whatever the `crossfade_duration` setting is, and only leaves that place where the music would fall away for too long:

- The outgoing track has ended once it stays 17 dB under its usual level. That is where the standard crossfade finds silence in a track at the usual playback loudness, but it does not take a track that plays softer for silence. Of what is heard of it, up to 25 dB under its usual level, at most the last 12 seconds are left out
- It looks for a lull: the mix, at the level each track has at that moment of the crossfade, stays 12 dB or more under the usual level of the tracks. Up to 3 seconds of that in all is part of a normal crossfade, and nothing changes
- With a longer lull it starts earlier in steps of half a second, until at most 1.5 seconds is left or another step no longer helps. It first gets up to 4 seconds longer, so that the outgoing track still plays to its end, and then ends earlier as well
- A crossfade that ends before the outgoing track does never fades out music at its usual level: at least half of the fade comes after the last moment the track is above 9 dB under that level. Nor does it end before the last sung word, where an analysis row of the outgoing track tells where that is
- It takes no more than half of a short incoming track
- The start of the incoming track is listened to as far as its audio is in the buffer already. What is not there yet counts as heard, so a source that only just keeps up with playback has its crossfades placed by the outgoing track alone
- The usual level of a track is its loudness, measured before or so far, so that a tail that is quiet all along is known to be an outro. Without one it comes from the audio itself, and a quiet start can then not be told from a quiet track

Singing and beats of both tracks can overlap in it, as nothing but the analysis knows where those are.

The ending fade (`EndingFade`) plays the radio style, and needs no analysis row either. It listens to the held-back tail and hands over where the outgoing track ends by itself, like a radio DJ does: the next track starts at its own full level where the outgoing one drops, and the outgoing one plays out and fades away under it.

- The drop is the last moment the tail is above 18 dB under the usual level of the track, so that soft last words and notes are still heard by themselves. That level is the loudness of the track, measured before or so far, at the gain it plays at. Without a loudness, or with one that does not fit the tail, it comes from the tail. So it does when the track or the stream has more than two channels: the loudness can then be that of another mix than the one that plays
- The outgoing track has ended once it stays 25 dB under its usual level. At most the last 8 seconds before that play under the next track, so a longer quiet outro is heard by itself first. A track that stops dead hands over within a tenth of a second
- With an analysis row of the outgoing track, the next track waits up to 2 seconds for the last sung word, which plays out however soft it is. In a recorded fade-out that is sung to the end it does not wait
- Silence at the start of the next track is skipped, as far as its audio is in the buffer already and for no longer than the outgoing track plays by itself. The mix can then always hand out at least as much audio as was there before it waits for the source
- Neither track is raised in level. The peaks of the overlap are limited like those of a segue

When the tail holds nothing that is heard, or the ending fade can not be built, the boundary gets the fitted crossfade.

Snapping the measured exit back to a downbeat can leave less than 8 seconds even though the measured exit has enough room. In that case the planner keeps the measured exit and accepts only a cut or a short segue. The overlap must be at most 8 seconds, with some quiet material and at least one track carrying the handover. The cue can skip at most one beat of the intro or the audible ending. Vocal and kick data must be reliable and free of detected clashes. Words must stay clear of the trims and the quietest third of each fade. A segue gets at most two outgoing bars, fades both sides and overlaps at most half a second of outgoing vocals. The mixer uses the fitted crossfade if any check fails.

### Planner Pipeline

The planner reads the two `AudioAnalysisData` rows and the available audio durations. Offline replays estimate the incoming window from the held tail and half the incoming track. `SmartCrossFadePlanner.plan()` runs the following steps.

1. `build_transition_context()` computes the frozen `TransitionContext`: the outgoing anchor (energy mix-out point, folded with the kick die-out and snapped to a downbeat) and audible end, the tier and what made it a quick fade, vocal masks, kick runs, mastered fade and coda zones, and the segue facts. A quiet but audible outro is anchored at its audible end and planned like any other tail.
2. The generators in `default_generators()` emit `CandidateSpec`s: bar ladders at several outgoing anchors and incoming entries, segue overlaps, filter outs and echo outs.
3. `CandidateFactory.build()` times each spec into a `Candidate`, a `TransitionPlan` (anchor, overlap, entry trim, tempo ramp) plus `PlanMetrics` (audible trim, vocal collision, kick clash), or drops it as infeasible.
4. `CandidateSelector` scores every candidate against every policy in `default_policies()`. The cue and the entire overlap must fit the available incoming audio. The lowest total penalty among the survivors sets the style and tier under the rules below. The selector then compares the timing of eligible alternatives within that choice.
5. `PlanAssembler.finalize()` adds the EQ handover to the winner only. It can adapt the winning blend or segue to the last kick or an exposed vocal line.

`SmartCrossFade.build()` then hands the plan to `TransitionRenderer` for the filter chain and `CrossfadeTimingInfo`.

When every candidate is rejected, or no blend or cut survives, a rescue pass tries late-anchored rungs, a segue (also for a beatmatchable pair) and, for a pair that can't be beatmatched, the dressed styles. Without a winner there, `FallbackCrossfadeFactory` ships a plain 8 second equal-power fade, or `EmergencyHandoffFactory` a 0.4 to 1 second click-free handoff when the fallback's vocal collision exceeds twice the candidate limits.

### Transition Styles

The plan's `TransitionStyle` says how it is timed and rendered. `TransitionContext.preferred_style` is `BLEND` for a beatmatchable tier and `SEGUE` for every other pair, and `OverlapPreferencePolicy` penalizes the other styles.

- `BLEND`: the beatmatched blend, on tier `FULL_BLEND` or `TEMPO_BLEND`. A pair is beatmatchable with the same meter, a BPM gap of at most 6 % and at least 8 regular downbeats before the anchor; above a 3 % gap the incoming track must also open on its beat, with a kick in one of its first two bars. `FULL_BLEND` also needs compatible keys, RMS data and 4/4. Up to 8 bars, 16 on a full blend between two near-instrumental decks, with a bass, mid and high EQ handover. The outgoing track ramps its tempo (rubberband, at most 6 %) before the overlap, over at least 10 seconds and at most about 0.3 % per second; `_drop_unneeded_stretch()` ships the blend unstretched when a deck has no kick in the overlap. A segue never replaces a surviving blend.
- `SEGUE`: an unsynced overlap where the outgoing track has gone quiet. The quiet tail runs from the last bar-smoothed point at or above -8 dB of the track's sustained level to the audible end, the quiet head from the incoming start to its first rise to that level. The overlap is their sum, capped at 15 seconds and the room, and shrinks in steps down to the cut's length (at least 2 seconds) for the selector to choose from; quiet material shorter than that gives no segue. Within the quiet material a side that is already quiet plays as recorded (`nofade`) and a loud side fades equal-power; a longer overlap fades both sides. A segue that fades both sides keeps the EQ handover. A segue replaces a cut only when it lasts at least as long.
- `FILTER_OUT`: 4 or 2 outgoing bars (2 across meters) under a high-pass that sweeps from 20 to 600 Hz along with the volume fade, so the outgoing kick drops out. It suits a pair in the same meter up to a 20 % BPM gap.
- `ECHO_OUT`: the outgoing dry signal stops on a downbeat, the beat before it repeats as four decaying taps at the outgoing tempo, and the incoming track starts at full level on its first downbeat. The mix runs through a -0.5 dB limiter. It suits a BPM gap above 20 % or a pair across meters.
- `CUT`: an unsynced volume fade without EQ: 4 bars up to a 12 % BPM gap, 2 bars up to 20 %, 1 bar beyond, at most 2 bars across meters.

A dressed style (`FILTER_OUT`, `ECHO_OUT`) replaces a winning cut whose kicks overlap for more than one beat, and wins on its own only in the rescue pass. The style that suits the gap (`TransitionContext.dressed_style`) wins when one survives, the other is the fallback.

The assembler can make two changes without moving either cue or changing the duration.

- `BASS_BLEND` releases the incoming bass shelf as the last outgoing kick ends. It needs at least two beats for the release, a gap of at least one beat before the planned swap and at least 6 dB of remaining attenuation. The incoming kick must run continuously from one beat before the exit through the swap. The other EQ schedules stay in place.
- `VOCAL_SEGUE` keeps a lone opening or closing line audible for more of a segue. Only one side fades, over at least two bars of the singing deck and within the quiet material. When more than half a second of singing sits in the low-gain third, a cube-root curve lifts that side. The other side plays at recorded level and must have no competing line through the lifted part.

Blends and segues can add two loud peaks, even with equal-power curves. The effective ceiling eases from full scale to -0.5 dB around the overlap and returns to full scale before solo playback. Paired gain ramps around a fixed limiter keep quieter audio within 0.01 dB of its original level. For tempo ramps that start at normal speed for at least half a second, the renderer plays the first 100 ms directly while Rubber Band warms up on the same samples.

### Clash Checks

Both checks only count what plays on both decks at once, so a voice or a kick on one side is never a clash.

- Vocals (`VocalCollisionPolicy`): rejects 2 seconds or more of overlapping vocals, or 0.35 seconds or more weighted by the fade's simultaneous gain (`4p(1-p)`), and penalizes less. It abstains when both decks read as singing throughout (`vocal_collision_reliable`), and such a pair gets no segue.
- Drums (`RhythmClashPolicy`): a bar carries a kick when its stored low band (20 to 120 Hz) reaches half the track's reference. It judges segues and dressed styles only, rejecting more than 2 bars of overlapping kicks, weighted the same way, and penalizing less. A blend beatmatches its kicks, and a clashing cut gives way to a dressed style at selection.

A segue may also run up to 15 seconds over loud material when neither deck sings near the boundary (vocal data required on both) and at least one of them has almost no kick there (`_beatless_long_qualifies()`).

### Choosing the Overlap

A longer overlap usually wins. With energy data on both tracks, `overlap_penalty()` weighs that preference against the music lost or obscured in the transition.

- Distant keys can shorten a blend with more than four loud bars together, or a segue with more than two. The quiet intro and outro do not count. A missing key carries no penalty.
- An instrumental passage can keep its length when the cues stay put. An eight-bar blend at a steady tempo needs aligned, active bars with bass on both decks, a strong drum part on at least one deck in every bar and no prominent midrange phrase. A segue with little or no kick on one side can start under the last sustained beat if the shorter fade would miss it. The outgoing bass must outweigh either lead range and the incoming rise must follow the outgoing drop.
- When the keys disagree, the planner also checks for a drum intro or outro across eight bars. It compares downbeats at playback speed, including the final tempo adjustment. Both tracks need sustained bass and little midrange after the first bar. One side must have no detected singing, strong bass with treble in at least six bars and a bass pulse whose attack repeats with the beat. A bassline alone is insufficient. This only removes the key penalty. Incoming vocals keep the normal key check, and trim and vocal costs still apply.
- A filter out can use two bars when the longer sweep still leaves both kicks audible together. On a sweep of eight seconds or less, a lone closing line can keep the longer sweep when the singer would still be present in the shorter one. The line needs room if it ends before the handover or the incoming track would still be quiet at half gain. When both tracks have active bass on most bars and active treble on at least half, the usual clash score decides.
- On blends, cuts and filter outs, the selector counts vocals below half gain while the other track can mask them. It leaves out the quiet intro, the time before the incoming music builds and the time after the outgoing music falls away. A cue past the quiet intro can skip a phrase that carries into the louder music. Those skipped seconds, including the quiet pickup, cost twice as much as seconds at low gain. A mastered fade that plays as recorded gets no extra fade penalty.

The alternative must survive the same checks, keep the tempo treatment and avoid increasing vocal or kick clashes. It must cover the incoming build as far as the original did, up to the earlier of the sustained rise or the groove, and leave room for the quiet intro.

An earlier handover can expose a pause after a loud first note, even at the same fade length. From the last third of the proposed fade through the original handover, a full bar below -12 dB relative to the incoming track's sustained level counts as a pause. The selector keeps music under it. If the incoming music is quiet in the last third, the selector also checks that it has reached its sustained rise and avoids moving the handover from an audible bar into a quiet one.

A blend or cut keeps the groove within a bar of the handover if the original reached that far. A blend also compares the incoming bar around each possible handover. Below the track's sustained level, the earlier bar needs at least 70% of the original bar's average RMS level. A louder peak at the original handover cannot rule out an earlier bar already at the sustained level.

A segue leaves room for the outgoing quiet tail after the incoming build. Without a detected groove it allows up to twice the quiet intro to reach the sustained rise.

A blend or cut can keep another bar of the outgoing song by ending on a nearby later downbeat with the same incoming cue. A cut or filter out can start the incoming song earlier to keep an opening phrase. If the chosen cue would skip more than half a second of singing, the selector can also try the untrimmed opening at the same duration and exit. It scores that candidate against all the same policies. A line that stays audible across the handover can carry the intro before the groove arrives. A tie keeps the initial choice.

### Logging and Replay

With the streams setting `smart_fades_log_level` at DEBUG, the planner logs one `planned transition:` line per boundary: style, tier, quick fade trigger (meter, tempo, beat grid or intro), strategy, winning generator, bars, overlap, BPM gap, whether a blend stretches, and a reason for a segue (quiet tail and head, curves, which deck sings and kicks) or a dressed style (the kick clash of the cut it replaced). VERBOSE adds the context line, the full per-candidate scoreboard and the adjusted totals when the overlap changes.

`scripts/smart_fades_replay.py` plans random track pairs from copies of a server's `audio_analysis.db` and `library.db` without playing anything, and writes `pairs.csv` and `summary.txt` (tiers, styles, overlap lengths, quick fade triggers, vocal and drum overlap, music style). To measure a planner change, run it on both sides with the same databases, seed and `--buffer`; `--code` loads `music_assistant` from another checkout. It reads analysis data and library metadata only, never audio.

```
python -m scripts.smart_fades_replay \
    --analysis-db ~/.musicassistant/audio_analysis.db \
    --library-db ~/.musicassistant/library.db \
    --n 3000 --seed 20261010 --buffer 45 --out /tmp/replay
```

## Audio Overlay

The audio overlay is a per-queue feature (configured via `player_queues/overlay`) that mixes a
sound effect — any `sound_effect` media item offered by a provider — into the queue's
audio stream:

- The overlay is either a file or URL (`LOCAL_FILE`, `HTTP`), which is looped, or a live stream
  of the provider (`CUSTOM`), see below.
- Mixing happens once per queue stream (ffmpeg `amix`), so all (synced) players consuming the
  stream hear the identical mix.
- The overlay plays on the flow stream only: it must play continuously across track
  boundaries, which is impossible with per-item stream requests. It can therefore only be
  switched on for a player with the "Continuous stream" playback method. Radio is the
  exception — it always plays as a single long-lived stream and is wrapped per-request instead.
- The internal PCM format is upgraded to F32 (like crossfade/DSP) for clipping-free headroom.
- Failures degrade gracefully: when the overlay source can not be resolved, playback simply
  continues without overlay; when the overlay input dies mid-stream, ffmpeg keeps passing
  the main audio. Music playback is never interrupted by the overlay.
- Note: audio already sitting in a player's (pre)buffer is unaffected by overlay changes,
  which is why the queue controller restarts playback on an audible change. For the same
  reason a seek can momentarily shift the overlay position — acceptable for ambient content.

A live overlay can follow what plays. The contract with its provider:

- `get_audio_stream()` is called for every queue stream, with the queue it is mixed into in
  `streamdetails.queue_id`. Its generator is closed when that stream ends for whatever reason: a
  stop, a seek, an error in the music.
- It hands over raw PCM in the format `arriving_audio_format()` gives. An encoded format is
  refused, because ffmpeg stops, and the music with it, on an input it can not open.
- It is mixed in from its first sample on, silence included, and is not looped.
- It is read as fast as the stream is built, which runs ahead of what plays, so the provider
  must not pace it.
- It holds a stream slot of its provider while it plays (see [Pacing](#pacing)). Without a free
  slot the music plays without the overlay.
- When it ends, fails or hands over nothing for 5 seconds (`LIVE_OVERLAY_TIMEOUT`), the music
  plays on without it.

## Multi-channel Streams

A stream has one of three widths: stereo, 5.1 (six channels) or 7.1 (eight channels,
`MULTI_CHANNEL_LAYOUTS`). There is no other width: a source of four channels plays in a 5.1
stream on a player that takes one, and is folded to stereo on every other player.

**Which width a stream gets** is answered in one place, `StreamsAudio.stream_channel_count()`
(`queue_item_channel_count()` for a queue item, `queue_channel_count()` for the most any track
of a queue can get, which the source selection ranks for). It is more than two only when all of this holds:

- the output channels setting of the protocol that renders the audio asks for 5.1 or 7.1.
  For a queue item that is the protocol a play request picks
  (`PlayerController.get_next_play_protocol()`): the output of the session that plays or is
  paused, else the one a fresh start selects, so audio prepared ahead of a start has the
  layout the start plays;
- the playable formats of that protocol list that channel count for the codec the stream goes
  out in. A layout the codec is not listed in gives stereo, never the next smaller layout;
- the protocol plays alone at this moment: a group, a player that leads other players right
  now and a player that plays along with another one or in a group get stereo. Whether the
  protocol can sync other players plays no part.

**The members of a player** so decide the width of the streams it starts: a player that is
set to 5.1 or 7.1 gets stereo for a stream that starts while a member plays along, and its
layout again for one that starts after the last member left. A change of width alone never
restarts a stream: a stream keeps the width it started with, and the next start (a play, a
seek, a next or previous track by command, a resume after a stop) takes the width the player
gets by then. A player with DSP that its protocol cannot keep per device in a group restarts
playback on a change of members for that reason, and that start has the width the members
give. One playback session can so hold two widths:

- a flow stream plays on in its width. The audio of an item is read in the width its player
  gets at that moment, and converted where the stream reads it: after a member joined a 5.1
  stream, a 5.1 file that follows fills the front pair, folded to stereo. An item the stream
  already reads ahead for a crossfade keeps the layout it is read in;
- the stream of a next track that a player takes ahead of time has the width of its own
  start, which can differ from that of the track before it. Two tracks of different widths
  play gapless without a crossfade: a crossfade is mixed in one layout, and what follows its
  overlap is the start of the next stream.

**A layout in another codec.** A player can list 5.1 or 7.1 in a codec that none of its
playback quality levels picks: a soundbar that plays 5.1 in Dolby Digital Plus only, and its
music in FLAC. Its streams then stay stereo in the codec of its playback quality, apart from the
single item stream of a queue item whose source has more than two channels
(`ItemDelivery.multi_channel_codec()`): that goes out in the first codec of the playable
formats that gives its stream the layout, by the rules above, and so in that layout.

- The choice goes by the channel count the stream details of the item name
  (`arriving_audio_format`), never by its provider. It is made the first time the codec of
  the item is asked for with its stream details loaded, and stands for the playback session,
  like the codec of a lossy source. Until then the item has the codec of the player, and
  nothing stands.
- So the url of an item can name the codec of the player while the item goes out in the
  other one: a Sonos speaker reads the urls of up to ten items ahead, by queue position. The
  request for a part of its HLS stream therefore takes the codec of the item, not that of the
  url (`ItemDelivery.hls_codec`), which also holds for an item that took the position of
  another one.
- Only an item that goes out with its length in that codec is moved (see
  [A Track as HLS](#a-track-as-hls)). An item that would be a stream without a length keeps
  the codec of the player, in stereo, and so do the flow stream, a radio station, a live
  source and an announcement.
- A stereo item and such an item have streams of different widths, so they play gapless
  without a crossfade, and two such items are mixed in their layout (see above).
- `PlayerProtocol.layout_channel_count()` is None for such a player, as its music plays in
  stereo: its room correction stays available, and is left out of a 5.1 stream as for any
  player. The DSP of the player runs on the six channels ahead of the encode.
- The output channels setting offers the layout, as for any codec that lists it, and bass
  management with it. The stereo upmix setting is not offered: no stereo source plays in the
  layout.
- Accepted limits: while the codec of the player does not go out as HLS (WAV or MP3), an item
  is answered in the codec its url names. An item with more than two channels whose url was
  made before its stream details were loaded then plays in stereo, and a stereo item that took
  the position of such an item plays in the other codec, on the front pair of the layout. An
  item whose provider names two channels where its file holds more stays stereo for the
  session. And an item that can not declare its length at its first request, after its codec
  was settled (its queue was set to repeat it with a crossfade in between), goes out as a live
  HLS stream in that codec.

Two limits are accepted. On a protocol whose members share one stream, a member that joins a
player playing 5.1 or 7.1 gets that stream until the next one starts: for a player that gets
each item as a stream of its own, that is the item that plays, and an item after it goes out in
stereo. A protocol that converts per member is not affected. And a player whose last member
left plays stereo until its next start.

**A protocol that pulls its audio** as raw PCM (`StreamsController.get_stream()`) and converts
it for each of its players itself picks the channel count of every pull, and says so in
`PlayerProtocol.pull_channel_count()`: for a source of a given channel count, and without one
for the most channels it pulls any source in. The core asks it for a width in three places only,
where it has to know the width of a pull before the pull is made: `queue_item_channel_count()`,
so the buffer of an item holds what the pull reads, `queue_channel_count()`, so the source
selection ranks for what the pull can carry, and the width check ahead of a crossfade in
a stream that is pulled, so two items are mixed only when both are pulled in the same count and
play gapless otherwise. A sync group answers with what its leader pulls. Before it is formed that
is what the member that would lead pulls with the others in its group (see the sync group
provider README), so the first track of a play is chosen and buffered for the group that plays it.
Sendspin is such a protocol: while a member of a group has a 5.1 or
7.1 layout, its session pulls a 5.1 or 7.1 source in that source's layout and a stereo source
in stereo, so there a stereo item and a 5.1 or 7.1 item play gapless and do not crossfade (see
the Sendspin provider README). `stream_channel_count()` and the selection of formats and
sample rates never ask it: the players of such a protocol keep the formats they have
without it.

The buffer, the PCM format of an item, of a flow stream and of a live source, the output
format and the announcement route all ask `stream_channel_count()`. What a stream sends to its
player has one layout from its start to its end, whatever its sources and their buffers hold.
The sample rates of such a stream come from the playable formats that list the layout. Every
item of the stream plays in the layout, so a mixed queue never changes format:

| Source | In a 5.1 stream | In a 7.1 stream |
|---|---|---|
| Mono | On front left and right, at its own level (see stereo upmix below) | The same |
| Stereo | On front left and right (see stereo upmix below) | The same |
| Four channels (quad) | Its own channels, centre and LFE silent | The same, its second pair on the surround speakers, the rear pair silent too |
| 5.1 | As it is | Its own channels, the surround pair on the surround speakers, the rear pair silent |
| 7.1 | Folded: its fronts, centre, LFE and side pair play 4.65 dB lower, the side pair as the surround pair, and each rear channel joins the surround channel of its side at -7.66 dB, so the sum can not clip | As it is |

**The surround pair** of a source of up to six channels plays on the surround speakers of 7.1,
the side pair `SL`/`SR`, whatever name its file gives that pair; the rear pair `BL`/`BR` exists
in 7.1 only. FFmpeg matches channels by their names, and the pair of a 5.1 stream has the name
of the rear pair of 7.1, so a conversion between up to six channels and more than six passes
FFmpeg's `5.1(side)` layout, in both directions (`_get_channel_conform_filter()`). That is one
rule for every place a conversion runs: a four-channel file plays the same on a 7.1 player
straight from its source as from its 5.1 buffer. The rule goes by the channel count, so it
holds for the less common layouts too: a single back centre (`4.0`, `4.1`) plays on both
surround speakers, 3 dB lower on each.

FFmpeg folds a file by the positions its header names: eight channels with wide fronts in
place of a side pair keep their only pair as the surround pair of 5.1. PCM names no positions,
so audio that is held in eight channels is 7.1 from there on. Where such audio is folded to
5.1 (a Sendspin member with a 5.1 layout, which takes it from an eight-channel pull), the only
pair of a file with wide fronts counts as the rear pair, and the back centre of a 6.1 file as
a part of it: against the other channels of the file both play 3 dB lower than where the file
itself is folded to 5.1.

**The buffer** holds the channels of its source: one and two channels as they are, whatever the
stream, and a wider source in stereo for a player that gets stereo when the item is prepared,
else in 5.1 up to six channels and in 7.1 above that, never in more channels than the player
gets then. FFmpeg folds where the source is decoded into the buffer, with `rematrix_maxval=1`
so that the fold has the same level in every sample format. A buffer of another width than
the stream that reads it is converted where it is read (`get_stream()`): a narrower one is
widened, mono duplicated to the front pair first, and a wider one (a 5.1 buffer for a stereo
flow stream that started before the last member left) is folded. A buffer of a wider source
that holds another channel count than its player gets now (the setting changed, the player
joined a group) is not valid for any read (`is_valid()`), so every path that reuses a buffer
makes a new one. A buffer of more than two channels has the byte bound of a DSD buffer.

**Stereo upmix.** The "Stereo upmix" setting (`get_stereo_sources()`, stored and looked up like
the output channels) of the protocol whose layout the stream gets, found the same way, says how a
mono or stereo item plays in a 5.1 or 7.1 stream. Off (front speakers only), the default, is the
widening above and nothing else. The two other choices (`get_ffmpeg_stereo_source_filter()`)
play the item about as loud as Off does, with similar bass:

- The item is split at 250 Hz (`_PLACEMENT_SPLIT_HZ`) by a Linkwitz-Riley pair of 24 dB per
  octave, whose two parts add up to the level of the source. The part below the split stays on
  the front pair at its own level. Copies of bass on more speakers add up in the room and on
  the LFE of bass management (below), so without the split the bass would change with the
  choice and the layout. With it the LFE holds similar bass for every choice. Two examples,
  measured where the difference is largest (the upmix in 7.1, a tone at the crossover
  frequency), not bounds: with a tone on the left and one 7 Hz above it on the right the LFE
  lies 0.1 dB above that of Off at the default crossover of 80 Hz, 0.5 dB at 120 Hz and
  2.8 dB at 200 Hz, the highest crossover, which lies close to the split. With one tone a
  quarter of a cycle apart on the two sides that is 0.1, 0.6 and 3.2 dB. The levels match the
  power of the speakers together, not every signal or every seat.
- All channel stereo plays the part above the split of each side on every speaker of that side,
  each at 1/√N of its level for the N speakers of a side (two in 5.1, three in 7.1), so
  together they carry the power of the one front speaker. Centre and LFE stay silent.
- Surround upmix runs FFmpeg's `surround` filter on the part above the split: what both sides
  share goes to the centre and what they do not to the surround speakers. It runs with the LFE
  channel silent, as a receiver that manages its own bass would otherwise play the bass twice,
  and with its look-ahead of 2048 samples (half its window, at every sample rate) padded at the
  end and trimmed off the start, so the upmix adds no delay, next to the part below the split
  too, and the item keeps its number of frames. The filter loses 1 to 3 dB over the speakers
  together, with the content and the layout, so its part gets 2 dB back (`_UPMIX_MAKE_UP_DB`):
  the upmix plays within 1 dB of the source on mono, one-sided and noise sources with nothing
  to three quarters shared by both sides. Those are the sources measured, not a bound for
  every recording.
- The fragment works in float from its start, whatever the format of the stream: its parts
  are added up again, which integer samples would round and clip on the way.

Accepted: the split turns the phase of the source, as every crossover does: a pulse of bass
peaks about 1.9 ms later than in the source. That raises the
peaks of a master that is clipped or limited to full scale. Measured on a master clipped 6 dB
into full scale: +2.2 dBFS for all channel stereo and +2.9 dBFS for the upmix, about 1 dB of
it from the make-up, on up to 0.3 % of the samples. The high-pass of bass management alone
takes the same master to +3.2 dBFS. Volume normalization turns such a master down ahead of the
placement. Without it those peaks clip where the stream becomes integers: at the output of the
read for a stream of integer PCM, at the output to the player for a float one.

A mono source is duplicated to stereo first. A source of more than two channels that plays
in a stream with a layout is never placed this way, also where its buffer holds it folded to
stereo. (A Sendspin group whose members do not share one layout plays a continuous stream in
stereo, and its members with a layout place that stream, whatever was recorded: see the
limits in the Sendspin README.) The placement is a fragment
(`ComplexFilter`) of the read of an item from its buffer (`get_queue_item_stream()`),
after the volume normalization of the item and in place of FFmpeg's own widening, which would
run ahead of every other filter. Only there is the channel count of the item known, so a queue
that mixes stereo and 5.1 items keeps one format and a crossfade mixes two streams of the full
layout. The analysis of a queue item reads its buffer and never sees the placement. A live source
follows the setting where it is widened (`_iter_audio_source_pcm()`), on the player of its
session, and its analysis gets the audio after the placement. An announcement and the audio
overlay stay on the front pair.

The placement has a memory: the filters of the split ring on for some milliseconds, and the
upmix works in windows of 4096 frames. A read that starts where music plays on would click
(a step of -11 dBFS on bass at -10 dBFS), so it starts the placement on the audio that came
before (`FilterLeadIn`) and cuts what the placement makes of that. The lead-in is
`get_stereo_source_lead_in()` frames long: a window of the upmix, counted back to a frame
where a window of a placement that ran from the first frame starts, as the upmix only repeats
its output on the same windows. The split has settled within 20 ms, which a window covers up
to 192 kHz.

- A read that starts inside an item (a seek, a stream that takes an item over, the rest of an
  item whose start a crossfade played) starts on the audio ahead of its position in the
  buffer of the item (`AudioBuffer.get_raw_stream()`), with silence for audio the buffer no
  longer holds.
- In a continuous stream the read of an item that plays right after another one, without a
  crossfade, starts on the end of the read before it, which the stream keeps in the one
  `FilterLeadIn` it gives its reads (`get_queue_flow_stream()`). The end reaches the
  placement at the gain it played at. A gain stage has given it that gain already. The gain
  of a `volume` filter is kept with the end, and the read it starts gives the end that gain
  and its own gain to its own audio only (`get_lead_in_gain_filters()`). So items join as
  their gained audio placed in one go, with the step their gains make where they differ, as
  without the placement.
- A track that was read ahead for a fade that does not play (the next track of an album)
  started on nothing. It is read again from its buffer when it would have started on the
  end that is held for it and its buffer still holds its start. Else the read that is open
  plays on and the track starts on nothing, as reading it again would open its source a
  second time.
- Starting on nothing is right for the first item of a stream, an item that fades in (over
  the item before it, or after a resume), an item that plays again from its start after a mix
  that failed, an item behind one that was not placed or that has another PCM format, and a
  read at another playback speed, which leaves no frame count to cut by. Each of these leaves
  its end to the item after it as any other does.
- The item streams of a player that plays its items gapless itself each start on nothing, as
  every filter of the player's output plan does there: only the player knows whether it plays
  the stream behind the item before it or after a skip, and audio the listener did not hear is
  no start for it. Where two tracks are cut from one continuous recording such a stream steps
  as any filter that starts there: -10.8 dBFS for the placement, -11.1 dBFS for a high-pass
  at 80 Hz of the user's and -12.1 dBFS for bass management on the same cut, against -42.7
  dBFS without any of them. Tracks with silence between them are not affected.

A read that starts on its lead-in lies within -100 dBFS of the same audio placed in one go,
each item at its own gain (measured at 44.1 and 48 kHz, -88 dBFS at 192 kHz). That holds
where the lead-in is audio: the end of the read before it, or audio its buffer still holds.
Accepted: the upmix looks half a window ahead, so it places the last window of an item that
ends without the item after it. In a continuous stream that window (85 ms at 48 kHz) lies
-45 dBFS from the two items placed in one go on bass with overtones at -10 dBFS, and -30 dBFS
on noise at -20 dBFS, without the click of a placement that starts on nothing.

Accepted too: an end is kept as the filters of its read got it, at the one gain of that read,
not as a limiter or a fade shaped it. So two joins in a continuous recording still step, on
the same bass signal: -11.5 dBFS where the limiter of a raised item worked on its last tenth
of a second and the item after it is not raised, and -14 to -20 dBFS where an item ends while
its fade-in after a resume still runs (a resume within its last three seconds).

**Output.** FLAC, WAV and raw PCM carry the layout, in the order FL FR FC LFE BL BR, in 7.1
followed by SL SR. A WAV stream of more than two channels gets the extensible header with the
speaker mask of the layout, one of one or two channels the plain 44-byte header. PCM of more
than two channels that is read from a process as it comes is cut in whole frames
(`iter_whole_pcm_frames()`), as a pipe read can end inside a frame of six or eight channels. An
announcement and the audio overlay play on the front pair.

**Analysis** never gets more than two channels: a mono buffer is read as it is, and a buffer
of more than two channels is folded to stereo per chunk in the analysis executor
(`fold_pcm_to_stereo()`, the same mix as FFmpeg's fold), once for the providers of a session
that read close together. A buffer that holds its source in another channel count (a 7.1
source in a 5.1 buffer, four channels in a 5.1 buffer) is not analysed: its stereo mix is not
the one a stereo play of the item measures. Only the count is compared, so six channels in
another layout than 5.1 (a 6.0 file) in a 5.1 buffer are analysed as 5.1.

**DSP** on a stream of more than two channels (`helpers/dsp.py`, `STREAM_SPEAKERS`):

- A DSP config names the speakers, not the channels of a layout. The surround pair is `SL`/`SR`
  in 5.1 and in 7.1, the rear pair `BL`/`BR` exists in 7.1 only, so a surround setting stays
  when the output changes between 5.1 and 7.1. FFmpeg's 5.1 layout names its surround pair
  `BL`/`BR`; the helper turns a speaker into the FFmpeg channel of the stream in one place
  (`_ffmpeg_channel()`).
- A filter set on all channels (equalizer bands, tone controls, gain, compressor, limiter)
  runs on every channel. A high or low pass set on all channels, as a filter or as an
  equalizer band, leaves the LFE alone, so it never cuts the bass the LFE carries; one set on
  the LFE itself runs on the LFE.
- An equalizer band, a high or low pass and the preamp per channel can be set on one speaker
  and run on that speaker only. On a stream without that speaker (a stereo stream, a 5.1
  stream for a rear speaker) the filter is left out. The overall preamp plays on every
  speaker, on top of the preamp of the speaker; a trim of a speaker the stream lacks changes
  nothing. For a stereo output a mono item is widened to the front pair ahead of the DSP, so
  it counts as the front pair and takes the filters of those speakers; for a one-channel
  output it stays mono and takes none of them.
- Speaker distances, on a 5.1 or 7.1 stream, delay each speaker by the time its sound reaches
  the listener earlier than that of the farthest speaker, in whole samples at the speed of sound
  (`SPEED_OF_SOUND_M_S`), with one `adelay`. A speaker without a distance is not delayed and
  does not count as the farthest. The filters put out the largest delay more than they take
  in; a delivery of a fixed length ends before those last samples. The delays are
  reported apart from the filters, in milliseconds per speaker
  (`speaker_delays_ms` of the DSP details), as a client on an older models version fails to
  read a filter list that holds the filter; such an output is never reported bit perfect.
  On a stereo or mono stream the distances delay nothing, as a room correction measured at the
  seat already holds the arrival times of the front pair; a filter stored for such a player
  stays in its config.
- Convolution uses the impulse response set per speaker (`per_channel_irs`) and leaves the
  stereo one (`ir_id`) out. Each speaker is convolved alone at the rate of its impulse
  response, as resampling the impulse response changes its level. Of a stereo file a left
  speaker takes the left channel, a right speaker the right channel and the centre and the
  LFE the mix of both.
- A convolution runs each speaker on a branch of its own that is added back to the stream,
  which keeps every other speaker bit for bit and the stream at its length.
- Room correction and the filters that exist for two channels only (balance, stereo width,
  crossfeed) are left out. Such a stream has no live DSP stage, so a change of its DSP
  restarts playback. The room correction setting of a player whose music plays in such a
  stream names the reason in `unavailable_reason`, and a measurement or comparison of it is
  refused (see the room correction controller's README).

**Bass management** (`CONF_BASS_MANAGEMENT`, off by default, stored and looked up like the output
channels) plays the bass of the main speakers of a 5.1 or 7.1 stream on its LFE channel, for a
player whose amplifier does not do that itself. The output plan (`get_player_output_plan()`)
builds it for every stream of that width that runs through the plan (an announcement that plays
on its own does not), so a stereo item that plays on the front pair has its bass on the LFE
too. On a stereo stream the stored setting does nothing. In the order of the plan:

- `bass_to_lfe_filter()` adds the main speakers below the crossover frequency
  (`CONF_CROSSOVER_FREQUENCY`, 80 Hz by default) to the LFE, each 10 dB lower
  (`BASS_MANAGEMENT_GAIN`): by the playback convention of the LFE channel, the amplifier or
  receiver plays it 10 dB louder than a main channel. The LFE keeps its own audio. The bass comes
  from a branch that is added back to the stream, which keeps every main speaker bit for bit and
  the stream at its length. The fragment works in float from its start, whatever the format of
  the stream, as the bass of several main speakers together passes full scale.
- `lfe_limiter_filter()` follows right behind it. The bass of every main speaker together takes
  the LFE over full scale, measured up to +5.3 dBFS in 5.1 and +7.5 dBFS in 7.1 with a 40 Hz
  tone at full scale on every channel. The limiter holds the LFE at full scale and never turns
  another channel down.
- Two high-pass sections of 12 dB per octave at that frequency take the bass off the main
  speakers. With the two sections of the low-pass in the fragment they make a Linkwitz-Riley
  crossover: a speaker and the LFE, played 10 dB louder, together have the level of the source
  at every frequency (not its waveform, as the crossover turns the phase). The fragment comes
  first, as it reads the main speakers with their bass.
- The DSP filters of the player follow, so a filter, a trim or a distance of a speaker works on
  what that speaker plays, the bass it got included.

So bass management hands on an LFE that never passes full scale and asks no more of the DSP of
the player than any channel at full scale does. The Safety Limiter of the user has one gain for
all channels: with loud bass on every main speaker it turns the speakers down 1.9 dB, as it does
for one channel at full scale. A gain the user puts on the LFE is the user's own, as on every
other channel, and the Safety Limiter of the user is what holds it.

Bass management is no filter of the user and is not listed with those, but its plan reports
`alters_audio`, so the output is never reported bit perfect. A change of the setting or of its
frequency restarts a stream that plays.

**A multi-channel player with a centre, surround or rear speakers** plays in a 5.1 or 7.1 stream
that holds the audio in the layout of its speakers, and each speaker picks its channels from
that stream. These helpers make that, for the provider of such a player:

- `get_layout_stream_channels()` names the stream of a layout (`ChannelLayout`): six channels
  for 3.0, 3.1, 4.0, 4.1, 5.0 and 5.1, eight for 7.1, and none for a layout that plays in a
  stereo stream (a stereo pair, 2.1 and 1.1). In a stream of six channels the surround pair of
  the layout is the surround pair of 5.1.
- `get_ffmpeg_layout_filter()` brings audio into the layout, in place of FFmpeg's own widening
  or fold of the channel count. A channel of the stream that the layout has no speaker for is
  silent to the sample. A 5.1 or 7.1 source is folded by the names of its channels in
  two `aresample` steps, into the speakers of the layout and back into the names of the stream,
  with `rematrix_maxval=1` as in the buffer: a channel without a speaker goes to the speakers
  next to it, and every channel is turned down so far that channels at full scale together
  reach full scale and do not pass it. The LFE of the source plays at the level of the other
  channels on a layout with a subwoofer and is dropped on one without (the levels are in the
  table below).
- A mono or stereo source is placed by the stereo upmix setting, as above, on the speakers the
  layout has. Off is the front pair. All channel stereo shares a side over the speakers of that
  side, which on a layout with one speaker a side (3.0, 3.1) is the front pair again. The
  surround upmix makes the speakers of the layout: into a layout without a centre or without
  surround speakers FFmpeg's filter loses a decibel more, so there its part gets 3 dB back
  (`_SMALL_LAYOUT_UPMIX_MAKE_UP_DB`). On the sources measured the upmix of 4.0 and 4.1 plays
  within 0.3 dB of the source. That of 3.0 and 3.1 lies between 1.8 dB under and 1.8 dB over
  it, as such a layout has no speaker for what the two sides do not share.
- `speaker_pick_filter()` is one `pan` that puts out the channels of a speaker, in the order
  the speaker is sent them, and nothing else. A speaker on one channel gets that channel in
  every channel it is sent.

The level of each channel of a source on a speaker of the left side and on the centre (the
right side mirrors the left one):

| Layout | 5.1 source | 7.1 source |
| --- | --- | --- |
| 3.0, 3.1 | front 0.586 + surround 0.414, centre 0.586 | front 0.414 + surround 0.293 + rear 0.293, centre 0.414 |
| 4.0, 4.1 | front 0.586 + centre 0.414, surround 0.586 | front 0.586 + centre 0.414, surround 0.586 + rear 0.414 |
| 5.0, 5.1 | as it is | every channel 0.586, surround 0.586 + rear 0.414 |
| 7.1 | as it is, its surround pair on the side pair | as it is |

**A continuous stream of such a player is built in its layout.** One that held every item as
plain 5.1 for the speakers to fold would play a stereo item too quiet, as the fold turns down
every channel it is given: 4.65 dB into a layout of three or four main speakers. So the
protocol that pulls the stream names the layout and its stereo upmix choice
(`get_stream(flow_layout=)`, a `FlowLayout`), in the channel count of the stream of that
layout, and its speakers pick their channels from a stream nothing folds again.
`get_queue_flow_stream()` hands the layout to every read of an item it opens: the read of the
item, the read ahead of a crossfade and the read after a mix that failed.

`get_queue_item_stream()` brings the item into the layout from what its buffer holds, after
the volume normalization of the item:

- A mono or stereo item is placed by the choice the layout names, whatever the player stores
  for itself, with the lead-in of a placement described above. So it keeps its level.
- A wider item is folded from the channel count of its buffer, behind its volume normalization
  as a fold by whoever plays it by itself is. A 7.1 item in a stream of six channels is folded
  twice, as its buffer holds it as 5.1: on a layout of three main speakers its fronts and
  centre play at 0.343 (0.414 when it plays by itself), its side pair at 0.243 and its rear
  pair at 0.172 (0.293 each), and on one of four main speakers every channel plays 4.65 dB
  lower (its fronts at 0.343 for 0.586). A layout of five main speakers plays it the same
  both ways.
- A layout with a speaker on every channel of its stream (5.1, 7.1) folds nothing: its
  stream is that of a player with that output and that stereo upmix choice.

Only the items of a continuous stream are read this way. An item of a player that plays item
by item, a radio station and a live source are read without the layout, also when a layout is
named for them, and whoever plays them folds them.

The output plan of a speaker (`get_player_output_plan()` with `channels=`) reads a 5.1 or 7.1
stream in this order:

- The bass. Next to a subwoofer every main speaker of the stream loses its bass through the two
  high-pass sections of the crossover, unless the user lets the main speakers play the full
  range. For the subwoofer `bass_to_lfe_filter()` puts on the LFE channel what it plays: the
  LFE of the audio at 1.58 (`SUBWOOFER_LFE_GAIN`) and the low-passed sum of the main speakers
  at 0.5 each (`SUBWOOFER_BASS_GAIN`), which is the mono sum a subwoofer gets of a stereo
  stream and the LFE 10 dB above it. A channel the layout has no speaker for is silent, so the
  sum holds the speakers of the layout. Of a mono or stereo source (`stereo_source=`) it holds
  the front pair alone: every placement keeps the part of such a source below its split at
  250 Hz there. The split has a slope, so a little of what a placement puts on the other
  speakers lies below 250 Hz too. The sum passes two low-pass sections next to
  high-passed main speakers and one next to main speakers at full range. A subwoofer with a
  crossover of its own gets the front pair of a mono or stereo source at its full range, and
  the sum of a 5.1 or 7.1 source through one section at 200 Hz
  (`OWN_CROSSOVER_BASS_TOP_HZ`), whatever the main speakers play: the full range of five or
  seven speakers together would keep its limiter busy. The level of the subwoofer follows as
  a gain.
- The DSP filters of the player, on the whole stream, so a filter, a trim or a distance of a
  speaker works on what that speaker plays: for the subwoofer the LFE with the bass it got.
  The plan names the channels the player has a speaker for (`player_channels=`), and only the
  distances of those count: a distance that is still stored for a speaker the player lost
  would otherwise make the others wait for it.
- The pick of the channels of the speaker.
- For the subwoofer a limiter at full scale, last. The LFE of the audio and the bass of the
  main speakers together pass full scale, measured up to +12.2 dBFS in 5.1 and +14.1 dBFS in
  7.1 with a 20 Hz tone at full scale on every channel. Behind the pick the limiter works on
  what the subwoofer is sent, whatever the DSP of the player added, and turns no other speaker
  down.

A speaker that plays the LFE next to other channels, such as a stereo device on the centre
and the subwoofer, plays what a subwoofer and a main speaker of their own play. Its plan is
those two plans side by side (`joined_chains_filter()`): the plan of a main speaker for its
other channels and the plan of the subwoofer for its LFE. Each reads the stream of the player
and runs every stage above, and their outputs are joined in the order the speaker is sent its
channels. So the level and the limiter of the subwoofer work on its LFE alone, and a filter of
the DSP that turns every channel down together (a limiter, a compressor) is given per channel
what it is given for a speaker of its own. The bass the crossover moves to the subwoofer and
the level of the subwoofer never turn its other channel down, and the LFE of the source
counts for such a filter as it does for every main speaker. The DSP of the player runs twice
for this speaker, as it does for two speakers.

Each of its channels is, to the sample, what a speaker of its own on that channel is sent in
one channel, with the DSP of the player on as well. A subwoofer of its own that is sent two
channels plays the same while its limiter is idle. Once the bass passes full scale it does
not: FFmpeg's limiter holds one channel back further than two equal ones. With a 20 Hz tone at
full scale on every channel of a 5.1 stream the subwoofer that is sent two channels plays
2.0 dB louder (RMS) than the one that is sent one channel and than the LFE of this speaker,
all three within full scale.

Of a stereo item on the front pair the subwoofer plays, to the sample, what the subwoofer of a
2.1 player plays of a stereo stream, at every setting of the crossover. That holds without a
DSP or a room correction of the player and while the limiter is idle: a filter of the DSP runs
ahead of the mono sum in a stereo stream and behind the bass rule here.

Of a stereo item on all speakers or upmixed it plays the bass of the front pair: that of a
stereo stream well below the split of the placement and less towards it, as the part that goes
to the other speakers rolls in below 250 Hz. No bound holds for a single note. Measured:

- A centred note on all speakers of 7.1, which has the most speakers a side: 0.04 dB less than
  of a stereo stream at 80 Hz, 0.19 dB at 120 Hz, 0.82 dB at 180 Hz and 1.06 dB at 195 Hz, at
  every setting of the crossover.
- The level between 20 and 200 Hz of the example signals (stereo noise with a 50 Hz tone on
  one side, and noise that is centred, on one side and partly shared): at most 0.3 dB less.
- The level between 500 Hz and 8 kHz of those signals, which only a subwoofer with a crossover
  of its own is sent: never more than of a stereo stream. 3.0 dB less on all speakers with two
  speakers a side and 4.8 dB less with three, and 0 to 2.2 dB less of the upmix. The sum of
  every speaker would be that much louder there, and up to 6.9 dB louder of the upmix, which
  loud passages would have the limiter turn down with the bass.

It does not play the same samples: the split of the placement turns the phase of the bass, for
the front speakers alike.

A continuous stream in the layout of the player does not tell which of its items are stereo,
so no plan of such a stream names a stereo source and its subwoofer adds every main speaker
for each item. The bass of a stereo item lies on the front pair, so well below the split of
the placement that sum is the bass of the front pair, as of a stereo stream. Towards 250 Hz it
grows with the part of the item on the other speakers, and no bound holds for a single note.
Measured against a stereo stream, at a crossover of 80, 120 and 200 Hz alike:

- A centred note on all speakers of 7.1: 0.07 dB more at 80 Hz, 0.31 dB at 120 Hz and 1.25 dB
  at 180 Hz.
- A note of the upmix in 7.1 that one side plays a quarter cycle ahead: 0.14 dB more at 80 Hz,
  0.64 dB at 120 Hz and 2.4 dB at 180 Hz.
- The level between 20 and 200 Hz of the example signals: at most 0.04 dB more at a crossover
  of 80 Hz and 0.4 dB more at 200 Hz.

A subwoofer with a crossover of its own gets every item of such a stream through the section
at 200 Hz, and a stereo stream at full range. The section takes 0.5 dB at 120 Hz and 2.2 dB
at 180 Hz, and the sum adds what the notes above show: at 180 Hz a stereo item is between
2.2 dB lower and 0.2 dB higher than of a stereo stream, and the example signals are up to
0.7 dB lower between 20 and 200 Hz.

The bass management setting above does nothing for a speaker of such a player, which splits
its bass by the settings of its own crossover. Every speaker next to a subwoofer reports
`alters_audio`.

## Changing the DSP while a stream plays

A stream can run the player's DSP filters in a filter process of its own, the live stage, ahead
of the process that encodes the stream. A stream with the stage plays a DSP change without a
restart. Any other stream runs in one process as before, and a DSP change restarts it. The
player's room correction runs in that process too, ahead of the filters, and a change of what
it plays counts as a DSP change. A room correction session can replace it in memory by a
version it previews (`set_room_correction_preview`), and switch it and the DSP off for a test
signal (`set_dsp_bypass`). The DSP details name the profile that plays, and none for a preview.
Their state is that of the player's DSP, so it is disabled while a correction plays with the DSP off.
An output whose audio either one changes is never reported bit perfect.

A correction can push audio at full scale over full scale, measured up to +1.5 dBFS for a level
only version, +2.8 dBFS with the bass timing and +4.4 dBFS with the full timing corrected. So
the output plan puts a limiter right after the correction while the player's DSP is off, built
as a Safety Limiter filter at its defaults and listed as one in the DSP details. With the DSP
on it adds none, the chain after the correction is the user's own. Every version of a preview
follows the same rule, also the one without correction. The limiter of volume normalization
sits ahead of the correction and follows its own rule: it stays while the player's DSP is off,
so such a stream can have both.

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
- Never: a mono stream, a live source with integer PCM, a track that goes out as a file or as
  an HLS stream with its length, and a provider that builds its own stream from the DSP filters
  (AirPlay, Snapcast, universal groups, MSX).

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
- While nothing reads the stream (a paused player), the change waits and takes effect at the
  next read. When the new process has still not caught up 3 s after the stream is read again,
  the stream keeps its old filters until the next change or the next stream.
- A change is heard once the audio the player holds ahead has played, about 10 s on HTTP
  players and about 2 s on Sendspin.

Playback restarts instead:

- on a stream without the stage, and after a group change
- when a member of a Sendspin session that plays without a filter process switches its DSP on:
  a member whose DSP was off and not saved within those 5 minutes when it started to play. The
  session that replaces it gives the member one, so its next changes play without a restart
- when the output channels change
- when a DSP change switches off the DSP that a track's volume normalization left its limiting
  to
- when the new chain has put out no audio after 5 s, or has not caught up with a stream that is
  read 3 s after its first audio. On audio that arrives as it plays, that is a chain that holds
  the audio back over half a second longer than the one that plays.
- when no stream of the player is open: the current track was handed over in full and the next
  one is not fetched yet, or it is the last track
- when the player fetched the next track while the stream of the track before still runs, and
  the next one handed out audio: that audio would play the old filters between the new ones of
  both tracks. The same holds for the next round of a track on repeat
- when a stream that plays fails to take the change with any error, such as a filter process
  that cannot start, also when another stream of the player took it. A stream that starts at the
  moment of the save takes the change as it starts, and keeps the filters it started with when
  that fails
- when the player would hear the change more than 5 s (`DSP_LIVE_HEARD_MARGIN_SECONDS`) after
  the head start of its stream, which counts as at least the 10 s of a buffered track: after
  15 s, and after 17 s on a live HLS stream, whose head start is rounded up to whole segments.
  Such a player holds more than the head start, as one that paused without closing its stream
  or one that reports a position that sticks, and the restart is heard sooner

How restarts for a DSP change behave:

- A DSP change within 3 s of a restart for a DSP change restarts nothing. Once the 3 s are
  over the newest change is handed over, or restarts playback once unless the stream that
  restart started already read it.
- While the restarted player does not report playing yet, for at most 30 s, a change waits the
  same way. A player whose queue a stop or pause command halted since the restart does not
  count as one that starts: a change then waits for nothing, and the next play reads it.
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

Pacing: a flow stream, a realtime stream (also every stream its provider gives as a radio
stream) and a live HLS stream with the stage are paced by the encoding process as any other
stream. Any other single item with the stage on a plain stream, a track or a radio item its
provider streams as a track, is paced by the server between the two processes, at the same pace.
A player that fetches it while it still holds the rest of the track before gets that rest counted
against the head start: the head start goes out at playback speed while the rest plays, so the
player holds no more than the head start and the stream does not stand still at the track change.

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
- The output details of a stream leave loudness out of the DSP's `filters` and report the boost
  it plays as `loudness_bass_db`, None when it plays none. A client on a models version without
  the loudness filter fails to read a filter list that holds one. Such an output is never
  reported bit perfect.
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
- A stream takes the new boost also where it would restart for a DSP save: when the player
  holds more of it than the head start, and when it is a next track that the player fetched
  while the track before still streams, whose start already handed out keeps the old boost.
- A track that goes out as a file has no stage, so each request for it is encoded with the boost
  of the volume at that moment. A player that goes on with a file in a new request after a
  volume change (a reconnect, or a seek back to the start, whose first 1 MB the server keeps
  and sends again as it was) hears the bass step there, without the 20 ms crossfade of a
  handover.
- AirPlay, Snapcast, universal groups and MSX build their own stream from the DSP filters and
  take no handover, so there the boost follows the volume at the next stream, as after a play,
  a skip or a seek.

## Stream Types

| Stream | Route or entry point | AudioBuffer | Described in |
|--------|----------------------|-------------|--------------|
| A single item without a length | `/single/...`, `get_stream()` | The item's: SEEKABLE, or ROLLING when it has no duration or can not seek | [The Length of a Stream](#the-length-of-a-stream) |
| A single item as a file | `/single/...` | The item's | [A Track as a File](#a-track-as-a-file) |
| A single item as an HLS stream | `/single/.../index.m3u8` and its segments | The item's | [A Track as HLS](#a-track-as-hls) |
| A single item as a live HLS stream | `/single/.../index.m3u8` and its segments | The item's | [A Stream without a Length as HLS](#a-stream-without-a-length-as-hls) |
| The flow stream | `/flow/...` (also as live HLS), `get_stream()` | One per item it plays | [Stream Entry Points](#stream-entry-points) |
| A radio station | `/single/...` (also as live HLS, or as a part of a file), `get_stream()` | ROLLING | [Radio Stations](#radio-stations), [Buffer Modes](#buffer-modes), [A Stream Asked for as a Part of a File](#a-stream-asked-for-as-a-part-of-a-file) |
| A live source that plays on the player | `/source/...` (also as live HLS, or as a part of a file), `open_audio_source_stream()` and `get_stream()` | No | [Live Sources](#live-sources), [A Stream without a Length as HLS](#a-stream-without-a-length-as-hls), [A Stream Asked for as a Part of a File](#a-stream-asked-for-as-a-part-of-a-file), [players README](../players/README.md#sleep-timer-announcements-and-audio-sources) |
| An announcement | `/announcement/...`, `get_stream()` | No: rendered once in memory for all its readers | [players README](../players/README.md#sleep-timer-announcements-and-audio-sources) |
| A live announcement | `/live_announcement/{session_id}.wav`, then played as an announcement | No: the speech is kept in memory | [Inbound Audio](#inbound-audio) |

## Configuration

The entries of the streams controller config (`StreamsController.get_config_entries`):

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `buffer_size` | String | Memory-dependent (`maximum` >=8GB, `balanced` >=4GB, `minimal` <4GB) | Audio buffer size preset |
| `volume_normalization_radio` | String | `fallback_dynamic` (Automatic) | Normalization method for radio |
| `volume_normalization_tracks` | String | `fallback_dynamic` (Automatic) | Normalization method for tracks, podcast episodes and audiobooks |
| `volume_normalization_fixed_gain_radio` | Float, -20 to 10 | `-6` | Fixed or fallback gain in dB for radio |
| `volume_normalization_fixed_gain_tracks` | Float, -20 to 10 | `-6` | Fixed or fallback gain in dB for tracks, podcast episodes and audiobooks |
| `volume_normalization_target` | Integer, -30 to -5 | `-14` | Target loudness in LUFS of volume normalization |
| `allow_crossfade_same_album` | Boolean | `false` | Whether to crossfade consecutive album tracks |
| `stream_source_mode` | String | `best_quality` | Which copy plays when a track has several: `best_quality`, `prefer_local` or `best_quality_per_track` |
| `upgrade_below_quality` | String | `off` | A chosen copy below this quality (`lossy_high`, `lossless`, `hires`) gives way to a better one |
| `publish_ip` | String | `auto` | The IP address players are told to reach the stream server on; `auto` picks the server's primary address |
| `bind_port` | Integer | `8097` | Port of the stream server |
| `bind_ip` | String | `0.0.0.0` | Network of the players: every local network (`0.0.0.0`), the one of an address of this host, or `all` to include those of containers, VMs and VPNs. The stream server listens on that address, or on every interface |
| `smart_fades_log_level` | String | `GLOBAL` | Log level of smart fades; `GLOBAL` follows the level of the controller |
| `analysis_speed` | String | `balanced` | How fast the background scan works: `slow`, `balanced` or `fast` (see [Audio Analysis](#audio-analysis)) |
