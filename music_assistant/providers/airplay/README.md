# AirPlay Provider

## Overview

The AirPlay provider enables Music Assistant to stream audio to AirPlay-enabled devices on your local network. It supports both **RAOP (AirPlay 1)** and **AirPlay 2** protocols, providing compatibility with a wide range of devices including Apple HomePods, Apple TVs, Macs, and third-party AirPlay-compatible speakers.

### Key Features

- **Dual Protocol Support**: The cliairplay binary automatically resolves the best route (RAOP, AirPlay 2 RAOP-compat or native AirPlay 2) from the device's mDNS TXT records
- **Pairing**: Supports pairing with Apple devices (Apple TV, HomePod, Mac) using HAP/HomeKit pair-setup (via the cliairplay binary) or legacy RAOP pairing (native)
- **Multi-Room Audio**: Synchronizes playback across multiple AirPlay devices from a single start instant, with a shared PTP clock daemon for native AirPlay 2 timing
- **Now-Playing Metadata**: Sends title/artist/album/artwork/progress — as DMAP over the stream for speakers, and additionally as MediaRemote over the native AirPlay 2 flow so an Apple TV renders the now-playing screen
- **Hi-Res Audio**: 24-bit playback (44.1/48 kHz) over the AirPlay 2 flow, enabled automatically for receivers that advertise 24-bit ALAC (except HomePods and sets of them) and switchable per player
- **Compressed Audio (AAC)**: the "High quality, compressed" level of the playback quality setting sends a speaker on weak Wi-Fi about a quarter of the data; lossless ALAC is the default everywhere
- **DACP Remote Control**: Receives remote control commands (play/pause/volume/next/previous) from devices while streaming
- **Late Join Support**: Allows adding players to an existing playback session without interrupting other players
- **Flow Mode Streaming**: Provides gapless playback and crossfade support by streaming the queue as one continuous audio stream

## Architecture

### Component Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                      AirPlay Provider                           │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │  MDNS Discovery (_airplay._tcp, _raop._tcp)              │  │
│  └──────────────────────────────────────────────────────────┘  │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │  DACP Server (_dacp._tcp) - Remote Control Callbacks     │  │
│  └──────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────┘
                              │
        ┌─────────────────────┼─────────────────────┐
        │                     │                     │
┌───────▼──────┐     ┌────────▼────────┐    ┌──────▼──────┐
│ AirPlayPlayer│     │ AirPlayPlayer   │    │AirPlayPlayer│
│   (Leader)   │     │  (Sync Child)   │    │(Sync Child) │
└───────┬──────┘     └────────┬────────┘    └──────┬──────┘
        │                     │                     │
        └─────────────────────┼─────────────────────┘
                              │
                    ┌─────────▼──────────┐
                    │ AirPlayStreamSession│
                    │  (manages session)  │
                    └─────────┬──────────┘
                              │
        ┌─────────────────────┼─────────────────────┐
        │                     │                     │
┌───────▼──────┐     ┌────────▼────────┐    ┌──────▼──────┐
│AirPlayStream │     │  AirPlayStream  │    │AirPlayStream│
│ ┌──────────┐ │     │ ┌────────────┐  │    │┌──────────┐ │
│ │cliairplay│ │     │ │ cliairplay │  │    ││cliairplay│ │
│ └────▲─────┘ │     │ └─────▲──────┘  │    │└────▲─────┘ │
│      │       │     │       │         │    │     │       │
│ ┌────┴─────┐ │     │ ┌─────┴──────┐  │    │┌────┴─────┐ │
│ │  FFmpeg  │ │     │ │  FFmpeg    │  │    ││  FFmpeg  │ │
│ └──────────┘ │     │ └────────────┘  │    │└──────────┘ │
└──────────────┘     └─────────────────┘    └─────────────┘
```

### File Structure

```
airplay/
├── provider.py           # Main provider class, MDNS discovery, DACP server
├── ptp_daemon.py        # PtpDaemon: the one PTP clock daemon of the server
├── player.py             # AirPlayPlayer implementation
├── speaker.py            # AirPlaySpeaker: a speaker of a set that plays as one player
├── stream_session.py     # Manages streaming sessions for synchronized playback
├── live_feed.py          # LiveFeed: makes one stream of a live source, at a short, fixed delay
├── pairing.py           # Pairing: HAP via cliairplay --pair-setup, RAOP native
├── helpers.py           # Utility functions (binary lookup, TXT serialization, etc.)
├── constants.py         # Constants and enums
├── stream.py            # Unified AirPlayStream (RAOP + AirPlay 2) driving cliairplay
└── bin/                 # Binary documentation and downloaded local artifacts
    ├── README.md
    └── cliairplay-*     # Downloaded during container build or local setup; not tracked
```

## Protocol Selection: RAOP vs AirPlay 2

### RAOP (AirPlay 1)

- **Used for**: Older AirPlay devices, some third-party implementations
- **Features**:
  - Encrypted, ALAC-compressed audio (handled automatically by the binary)
  - Password protection support
  - Device-reported volume feedback via DACP
- **Binary**: `cliairplay --protocol raop` (based on [libraop](https://github.com/music-assistant/libraop))

### AirPlay 2

- **Used for**: Modern Apple devices, some third-party devices
- **Features**:
  - Better compatibility with newer devices
  - More robust protocol
  - Required for some devices that don't support RAOP
  - 24-bit audio support (native AirPlay 2 flow), enabled automatically from the
    formats the receiver advertises in its `/info` response (`supportedAudioFormatsExtended`,
    else the legacy `supportedFormats`). Both the realtime and buffered stream tables
    count: receivers understate them, and an Apple TV lists 24-bit for its buffered
    stream only while rendering it fine on the realtime stream. Only the 24-bit
    sample rates the receiver lists are used (Shairport Sync lists, and decodes, 48 kHz
    only). The per-player 24-bit toggle switches it on by hand for a receiver that
    lists no 24-bit format. HomePods, and the sets of devices that play on them as one
    player, default to 16-bit: their 24-bit packets exceed the network MTU and crackle on
    a lossy WiFi link. The toggle of a set switches 24-bit for all of its HomePods.
  - AAC (AAC-LC, 256 kbit/s, 44.1 kHz / 16-bit) at the compressed playback quality level,
    only when the user picks it. It goes over the buffered stream with PTP timing, so the
    level is not offered in the RAOP, NTP and compatibility streaming modes, whatever the
    24-bit toggle says. `aac_supported` tells whether a receiver can be sent it: first from
    the buffered format table in its `/info` response, then from the `aac_formats` the
    binary reports of each native stream, which also knows the receivers that list AAC
    but stay silent on it (an Apple TV). HomePods refuse the `/info` probe, so they are
    offered the level until a stream tells otherwise. A set is offered it when all of its
    HomePods can be sent it. The binary falls back to ALAC by itself, and the stream takes
    over what it reports (`AirPlayStream.output_codec`), so the playback details name the
    codec that goes out. In a Sendspin group they name the PCM format of the group. Each
    member of a group has its own level: the shared session audio keeps its format, and a
    member that is sent AAC converts it for itself.
- **Binary**: `cliairplay --protocol airplay2` (native implementation, no OwnTone dependency)

### Automatic Selection

Route selection is automatic; there is no protocol picker. The provider passes
`--protocol auto` together with the device's full `_airplay._tcp` TXT records
(`--txt`). The **binary** then resolves the route from the advertised feature
bits: RAOP vs AirPlay 2, native vs RAOP-compatible flow, transient pairing vs
stored-credential pair-verify, and PTP vs NTP timing.

For MA-side planning decisions (which pairing flavor to run, which service/port
to target) the same feature-bit test the binary uses is mirrored in
`supports_airplay2()`: any device advertising AirPlay 2 gets AirPlay 2, RAOP is
only used for devices that do not support it.

One exception: an AirPlay 2 shairport-sync receiver advertised from this host
(e.g. a Home Assistant add-on) gets `--protocol airplay2-compat` on Automatic.
Its nqptp and MA's PTP engine both need UDP 319/320, so the native lane can't work.
MA's own AirPlay receiver is not affected: it is timed by MA's PTP daemon
(`--nqptp-compat`, see `ptp_daemon.py`) and filtered out of discovery anyway.

### Streaming mode (escape hatch)

The only user override is the advanced per-player `streaming_mode` selector. It
pins the protocol/timing lane for a device whose automatic route misbehaves, and
each option is offered only when the device can actually use it: the AirPlay 2
lanes need AirPlay 2 support and legacy RAOP needs an advertised `_raop`
service. The modes map onto the binary's `--protocol`/`--timing` arguments.
Music Assistant never writes the setting itself: when an automatic route
conclusively fails (a device that advertises PTP but never answers a clock
probe, or a native control channel that fails after its keepalive retries) it
logs a warning pointing at this selector and leaves the choice to the user. The
usual cause of a control channel failure is a network dropout, and a persisted
automatic switch would outlive it and pin the player to a lane the device may
not even accept.

The selector is hidden only for RAOP-only devices (no alternative lane; a
stray persisted value is ignored). AirPlay-2-only devices get the AirPlay 2
lanes without RAOP: they are the class the NTP escape exists for.

## Discovery and Player Setup

### MDNS Service Discovery

The provider discovers AirPlay devices via two MDNS service types:

1. **`_airplay._tcp.local.`** - Primary AirPlay service (preferred)
   - Contains detailed device information
   - Announced by most modern devices

2. **`_raop._tcp.local.`** - Legacy RAOP service
   - Fallback for older devices
   - If only RAOP service is found, provider attempts to query for AirPlay service

### Player Setup Flow

1. **MDNS service discovered** → `on_mdns_service_state_change()` in [provider.py](provider.py)
2. **Extract device info** from MDNS properties:
   - Device ID (from `deviceid` property or service name)
   - Display name
   - Manufacturer and model (via `get_model_info()` in [helpers.py](helpers.py))
3. **Filter checks**:
   - Keep a speaker of a home theater set as a speaker of that set, never a player (see [Home Theater Sets](#home-theater-sets)); this runs before the next check
   - Skip if the player controller does not want the device (`mass.players.wants_protocol()`: the player is disabled, or its AirPlay output is switched off)
   - Skip ShairportSync instances running on the same Music Assistant server (to avoid conflicts with AirPlay Receiver provider)
4. **Create the protocol object** → `AirPlayPlayer` instance
5. **Register it** → `mass.players.register()`: the controller finds the player of the device (or creates one) and attaches the protocol to it

A record for a device that is already attached only updates its discovery info, so the
replay of the cached mDNS records (when the provider loads, and on every discovery request of the
players controller, such as when a player is enabled or removed) offers exactly the devices that
have no attached protocol. A device whose services
disappear from mDNS is unregistered: its player stays, unavailable, until the device returns.
Before that, the device is asked for its `_raop._tcp` record at its own address
(`mass.discovery.async_confirm_mdns_service()`): a record can run out without a goodbye when
multicast between the server and the device gets lost, as happens over Wi-Fi, and a device that
restarts its network says goodbye but is back within a few seconds. A device that answers, or
announces itself again, within 5 seconds keeps its player and its stream, and its answer brings
the record back to the mDNS browser. While multicast stays lost, this repeats each time the record
runs out again, about every 19 minutes. Each device is waited for by itself
(`confirm_mdns_service_removed()`), so several that leave together do not hold each other up. A
device that has a `_raop._tcp` record on the network by then is not removed: it came back, or it
goes by a new name.

### Device Address

A player gets its address from the mDNS records of its device. A record leads to an address only
through its host name, and two devices can answer for one name (some announce a generic one such
as `localhost.local`). So the device at an address decides (`AirPlayPlayer.select_address()`): a
player takes the first address of its record where the device answers `/info` with the player's
own id, or with no id at all (an Apple device refuses the request). When another device answers at
every address, the player keeps the address it has. The same `/info` answer gives the audio
formats of the device.

A new player is registered on the preferred address without waiting and checked right after. A
later record with another preferred address is checked in the background; a newer record replaces
that check, and a record back on the current address stops it. A device without an
`_airplay._tcp` record serves no `/info` and moves to a new address directly.

### Home Theater Sets

An Apple TV can use one HomePod, or a stereo pair of them, as its speakers. It never passes a
stream on to them, so Music Assistant plays such a set as one player: the protocol of the Apple
TV is the player of the set (named after the room, multi-channel with a stereo layout for a
pair), and the HomePods are fed directly as its speakers.

- The set is read from the `_airplay._tcp` records only, and only from the keys that stay the
  same whoever plays to the devices: the Apple TV carries `psgid`, `psgtp=1` and `pgmid=0`, each
  HomePod the same `psgid` with `pgmid` above zero (`parse_set_membership()` in
  [helpers.py](helpers.py)). `gid`, `pgid` and `igl` change with every session.
- A HomePod named by its set is an `AirPlaySpeaker` ([speaker.py](speaker.py)), which is never
  registered. It plays with the settings, password, output settings and volume of its set,
  otherwise with the defaults of its device, and stores nothing itself. Its state, commands and
  stream loss count for its set. Only a current `_airplay._tcp` record makes it available: after
  a goodbye of either of its records, a `_raop._tcp` record alone does not. One that goes away
  while it plays stays a speaker of its set until its stream ends.
- The speakers start the session of the set. The Apple TV joins it as a late joiner after all of
  them, as its session resets when its SETUP goes out before the one of a HomePod (measured), and
  in the background, so the music never waits for it. It is fed silence and sent no volume: it
  only shows what plays and takes the commands of its remote. When its stream ends it is added
  once more, and again whenever a speaker of its set joins late; each seek or resume it misses
  gives it a retry of its own, and one that misses a pause joins again once the music plays
  again. It never stops or fails its speakers. A speaker that sets up resets the session of the
  Apple TV, which then reports another sender (measured), so right after a speaker joined that
  report does not keep it out. Power and wake act on the Apple TV, as for a plain Apple TV,
  which needs to be paired for this.
- The volume of the set is the one of its HomePods, which is not the native volume of the
  Apple TV. The Apple TV's protocol keeps a transient MRP tunnel to one of them, the first that
  answers, whether or not the Apple TV itself is paired: each HomePod reports and sets the one
  volume of the whole set (measured). Over it the set follows changes made elsewhere, also while
  it plays, and while it is idle its volume and mute go to the HomePods.
- The set has the 24-bit toggle, off by default as for a HomePod, and its HomePods follow it,
  as they do its playback quality level.
  The Apple TV is fed 16-bit in a session of the set, and the format of the bridge in a
  Sendspin group.
- The player option "Play on HomePods only" leaves the Apple TV out: no session to it, no
  wake and no power control (the players controller powers a player on before it plays), and
  no pairing needed.
- A set plays on all of its speakers or not at all: a speaker whose stream ends, or that stops
  taking audio, stops its set, or takes it out of the group it plays in. A set that joins a group
  that plays and one of whose speakers fails to join does so too, without a return to that group,
  as a start of the set fails as a whole; its speakers that were not started yet are left alone. A
  speaker that was away or not found yet when its set started is added to the session once it is
  there; if it cannot join then, the set plays on what is there.
- When the set protocol is attached and both current records name a speaker, the player that
  speaker had before is removed (`mass.players.remove_absorbed_players()`).
- While the player of the Apple TV is disabled, its HomePods are players of their own. Without
  the Apple TV on the network, the player of the set is unavailable and its HomePods stay
  speakers.
- In a Sendspin group the bridge of the set feeds its speakers, each anchored on the Sendspin
  timeline as a join, and the Apple TV after them as in a session of its own: fed silence, sent no
  volume, added once more when it fails but not after it ended its session itself (unless a
  speaker of the set just set up again, which ends it too), and never stopping its speakers. A
  speaker that comes back while the set plays and cannot join is left out until it comes back
  again, and a set with no speaker left in the stream stops, as in a native session.

A stereo pair of HomePods without an Apple TV plays as one player the same way: the protocol
of the first HomePod is the player of the pair (named after the room, multi-channel with a
stereo layout), the second is its speaker, and both are fed the whole stereo stream.

- Both HomePods carry the id of the pair (`tsid`). Their records tell no roles: while nobody
  plays to the pair the group id has its idle pair form `<tsid>+<digit>+<id>`, the same on both
  HomePods once the pair settled, and during a session it is the id of that session.
- Which HomePod carries the pair is decided once and kept (in memory only): the one whose stored
  player is the multi-channel room; else, with both records seen, the only one that has a stored
  player at all (the player of the other is removed once the pair formed, while the room stays
  stored as the player it was until it attaches again), or otherwise the one with the lowest
  protocol id. Until then both are left alone.
- The player the second HomePod had before is only removed when both current records are in
  their idle pair form, never on a remembered one, and never when that player is a
  multi-channel room.
- A HomePod that is in a pair and in the set of an Apple TV belongs to the set of the Apple TV.

### Protocol ID Format

Protocol IDs follow the format: `ap{mac_address}` (e.g., `ap1a2b3c4d5e6f`). The player a
protocol belongs to has an id of its own, minted when the controller creates it. Only a player
that keeps an id it already has in the stored config can have the protocol id as its id.

## Pairing for Apple Devices

Apple TV and Mac devices require pairing before they can be used for streaming.

### Pairing Protocols

1. **HAP (HomeKit Accessory Protocol)** - For AirPlay 2
   - Delegated to the cliairplay binary: `cliairplay --pair-setup --client-name <name> --port <port> --dacp <id> <ip>`
   - The binary POSTs `/pair-pin-start` (device shows its PIN), reads the PIN from stdin,
     performs the SRP/HomeKit exchange and prints `CREDENTIALS: <192 hex chars>` on stdout
   - Using the binary guarantees the pairing identity is byte-identical to what
     pair-verify uses at stream time

2. **RAOP Pairing** - For AirPlay 1 (native Python implementation)
   - 3-step SRP authentication with plist encoding
   - Ed25519 key derivation from auth secret
   - AES-GCM encryption
   - Produces `client_id:auth_secret` format credentials (the secret is passed
     to the binary via `--secret` at stream time)

### Pairing Flow

1. **Start pairing** (config action) → the pair-setup process starts and the device displays its 4-digit PIN
2. **User enters PIN** in Music Assistant configuration
3. **Complete pairing** (config action) → the PIN is fed to the pairing process/exchange
4. **Store credentials** in player config (protocol-specific key: `raop_credentials` or `airplay_credentials`)

**Important**: The DACP ID used during pairing must match the ID used during streaming (pair-verify signs with it). The provider uses the first 16 hex characters of `server_id` as a persistent DACP ID to ensure compatibility across restarts.

## Streaming Architecture

### Audio Pipeline

```
┌─────────────────────────────────────────────────────────────────┐
│                    Music Assistant Core                          │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │  Queue Manager (assembles tracks into continuous stream) │   │
│  └─────────────────────────┬────────────────────────────────┘   │
└────────────────────────────┼─────────────────────────────────────┘
                             │ PCM Audio (44.1kHz, 32-bit float)
                    ┌────────▼─────────┐
                    │ StreamSession    │
                    │ _audio_streamer()│
                    └────────┬─────────┘
                             │ Chunks of PCM audio
        ┌────────────────────┼────────────────────┐
        │                    │                    │
┌───────▼──────┐    ┌────────▼────────┐   ┌──────▼──────┐
│   FFmpeg     │    │    FFmpeg       │   │   FFmpeg    │
│ (resample,   │    │  (resample,     │   │ (resample,  │
│  filter,     │    │   filter,       │   │  filter,    │
│  convert)    │    │   convert)      │   │  convert)   │
└───────┬──────┘    └────────┬────────┘   └──────┬──────┘
        │ PCM s16le (16-bit) │ or s32le (24-bit hi-res)
        │                    │                    │
┌───────▼──────┐    ┌────────▼────────┐   ┌──────▼──────┐
│  cliairplay  │    │   cliairplay    │   │  cliairplay │
│  (RAOP       │    │  (AirPlay 2     │   │  (RAOP      │
│   protocol)  │    │   protocol)     │   │   protocol) │
└───────┬──────┘    └────────┬────────┘   └──────┬──────┘
        │                    │                    │
        │ Network (RTP)      │ Network (RTP)      │ Network (RTP)
        │                    │                    │
┌───────▼──────┐    ┌────────▼────────┐   ┌──────▼──────┐
│ AirPlay      │    │  AirPlay        │   │  AirPlay    │
│ Device 1     │    │  Device 2       │   │  Device 3   │
└──────────────┘    └─────────────────┘   └─────────────┘
```

### Stream Session Management

The `AirPlayStreamSession` class in [stream_session.py](stream_session.py) manages streaming to one or more synchronized players:

1. **Initialization** (`start()` method)
   - Connects every member before anchoring playback. A member synced to the group leader
     that fails to spawn its CLI or to connect is left out and handled as a lost stream (see
     [Lost Stream Recovery](#lost-stream-recovery)): it leaves the group and re-joins it later.
     The start still fails as a whole when the leader, a speaker of a set (a stereo pair, the
     HomePods of an Apple TV) or every member fails
   - Connects a player that plays alone once more, after `AIRPLAY_RECONNECT_DELAY`, when the
     receiver reset or refused the connection while it was being set up: a Samsung speaker that
     still plays from another sender drops that sender and takes the new connection down with
     it. A receiver that does not answer, or that answers with a refusal (a password, a
     pairing), fails the start at once. No audio was asked for yet at that point, and the start
     still holds the lock of the player, so a stop given meanwhile comes after it
   - Wires each member's ffmpeg into its persistent CLI stdin and starts feeding audio
   - Waits until every member's binary confirms the feed flowing (`[STATUS] audio`),
     then sends one shared audible start instant with an anchor lead
     (400 ms solo / 500 ms warm group / 2500 ms cold group, see
     `AIRPLAY_COLD_GROUP_START_LEAD_MS`); readiness is fully event-driven, so no
     setup time is guessed and the binary bursts the receiver pre-fill after START.
     A cold group whose members all stream buffered first anchors far out
     (`AIRPLAY_ANCHOR_SEAT_LEAD_MS`), so a receiver that accepts its anchor late
     costs the others no audio already sent

2. **Client Setup** (per player, `_start_client()` method)
   - Creates an `AirPlayStream` instance with the player's PCM format
     (16-bit default, 24-bit s32le for a 24-bit capable receiver)
   - Starts the CLI process and connects to the receiver without anchoring playback
   - Configures FFmpeg for audio format conversion and optional DSP filters,
     feeding its output into the CLI's persistent stdin

3. **Audio Streaming** (`_audio_streamer()` method)
   - Receives PCM audio chunks from Music Assistant core
   - Distributes chunks to all players via FFmpeg, in pieces of at most
     `AIRPLAY_FEED_SLICE_MS` of audio, one write round each: a round holds the session
     lock until every member took its piece, so a late joiner waits for one round
     rather than a whole source chunk
   - Tracks elapsed time based on bytes sent
   - Handles silence padding if audio source is slow

4. **Connection Monitoring**
   - Waits for all devices to connect and confirm audio flowing before anchoring playback
   - Monitors CLI stderr for connection status and errors
   - Takes out a member that plays but stops taking audio, before the others run dry: once
     another member took its chunk, it gets `AIRPLAY_MEMBER_WRITE_GRACE` and then leaves its
     group like a lost stream and re-joins it (see [Lost Stream Recovery](#lost-stream-recovery)).
     With a live source the others have far less audio left, so there it gets
     `AIRPLAY_LIVE_MEMBER_WRITE_GRACE`. The grace only counts while the event loop runs on time,
     so a stalled loop takes nobody out. A member that has not played since its START, or plays
     alone, is waited for up to 35 s

### Flow Mode Streaming

AirPlay uses **flow mode** streaming, which means:
- The entire queue is streamed as one continuous audio stream
- Enables true gapless playback between tracks
- Supports crossfade between tracks
- Once started, the stream continues until explicitly stopped

### Announcements

An announcement is mixed into the audio the player is already rendering: the binary
overlays the clip on the outgoing stream with the music ducked underneath, without a
flush or a re-anchor, so the group timeline is untouched. Native announcement support
is therefore only offered while there is live playback to mix into — an idle player
gets the generic announcement handling from the players controller instead.

The clip file is wrapped in ducked silence, because the binary holds the duck for the
whole file:

| Part | What happens |
|---|---|
| lead-in | music already ducked, nothing said yet — the announcement volume is raised here |
| clip | the announcement itself, at the announcement volume |
| tail | music still ducked — the volume is put back here |

Both volume changes are timed on the audible instant the binary acks, and they travel
through the players controller so they land on whichever control owns the output (see
[Volume Ownership](#volume-ownership)). Neither is ever heard as the music changing
level. The duck is deepened by exactly the size of the volume bump, so the music keeps
the same perceived level underneath while the clip gets louder.


## Multi-Room Synchronization

### Synchronized Playback

The provider supports synchronized multi-room audio by:

1. **Using a single `AirPlayStreamSession`** for the group leader and all sync children
2. **Coordinating start times** via NTP timestamps
3. **Distributing identical audio** to all players simultaneously
4. **Per-player sync adjustment** via `sync_adjust` config option (in milliseconds)

### Group Management

- **Leader**: The primary player that manages the stream session
- **Members**: Child players synchronized to the leader
- **Adding members**: Use `set_members()` method in [player.py](player.py)
- **Removing members**: Stream continues for remaining players

### Late Join Support

When adding a player to an already-playing session (`add_client()` in [stream_session.py](stream_session.py)):

1. **Ring buffer**: Session maintains a few seconds of recent audio chunks in memory
2. **Anchored past receiver readiness**: The joiner's START is commanded no earlier than the instant its binary projects the receiver's clock becomes usable, and the binary acks the instant it can truly honour
3. **Anchor first, then prime**: The joiner's START is sent before the buffered chunks; pre-START the binary only buffers its bounded ring and sends nothing, so anchoring first lets it drain the prime as it streams in
4. **Content mapped onto the acked instant**: The stream position due at that instant is primed from the ring tail (when it is at or behind the write head) or skipped off the head of the live feed (when it is ahead). There is no catch-up: the binary makes the first post-START stdin byte audible exactly at the acked instant and freezes the anchor there

**Note**: A joiner's anchor never comes closer than a floor: `AIRPLAY_LATE_JOIN_PROJECTED_HEADROOM_MS` when its binary reported a projection, which governs the anchor wherever it lands later, and the deeper `AIRPLAY_LATE_JOIN_MIN_HEADROOM_MS` when none arrived, which then carries the whole anchor. A negative sync offset commands the joiner that much earlier, so its anchor moves that much later. The binary also runs a post-commit clock verification that can pull an anchor forward, but it only arms when the receiver has still not probed by the time it reads the START, and only for an anchor that clears the receiver queue depth plus 500 ms. The deeper defaults in `AIRPLAY_BUFFER_DEPTH_DEFAULTS` ([constants.py](constants.py)) reach past ~2 s of effective depth, where a joiner's anchor no longer clears that — by design: the queue starts releasing frames one depth *before* the anchor, and a line with audio on the wire cannot move.

**Stalled joiners**: A joiner whose receiver never answers the server's PTP clock renders silence, so it is removed from the session again (`remove_stalled_joiner()`) and the group plays on without it. The binary only reports that stall (`state=stalled`) at least five seconds after the join's START, well after the join is in place, so the removal follows the report rather than holding up the join.

### Stalled Source Recovery

When the audio source stalls, every member's binary recovers from the dry feed on its own.
A realtime member pads silence and shifts its playout later by about its queue depth
minus 250 ms (reported as `[STATUS] REANCHOR`); a buffered member keeps its timeline.
So members on different routes or queue depths come out of a stall on different
timelines.

The session therefore compares the members' shifts once the stall is over
(`AIRPLAY_STALL_SETTLE_SECONDS` after the last report). When they differ by more than
`AIRPLAY_STALL_SHIFT_TOLERANCE_MS`, it restarts the playback at the current position
through the players controller, the same flush and shared start as a seek. Members that
shifted alike stay in sync and are left alone. A late joiner counts from the group shift
it was mapped onto. Restarts back off (`AIRPLAY_STALL_RESYNC_HOLDOFF`, doubling), so a
source that keeps stalling cannot restart the group in a loop.

### Live Source Re-sync

A live source can jump to another position while it plays. The plugin of one that does not tell
so in its play times (Spotify Connect) then calls `resync_live_source()` on the player, and
`AirPlayStreamSession.resync_live()` takes the new position for the audio that is fed next. What
is queued for the receivers plays out first: that is about half a second
(see [Live Sources](#live-sources)), less than the members need to start again. The receivers
are sent their new position, and that position becomes the base a later joiner maps onto.

A source with play times flushes its audio itself. That goes the same way, but drops what is
queued: the members are flushed and their ffmpeg is restarted as a warm `replace()` does (so the
Apple TV of a set is waited for, started and added again the same way), but on the same source,
which keeps feeding, and they are re-anchored on a short lead.

A session without a live timeline (not started, parked, paused, or its source ended) is left
alone, and so is media that started while the re-sync waited for the player: each of those plays
a new stream from the source's position anyway.

### Live Sources

A live source, such as Spotify Connect, a line-in or the AirPlay Receiver, has to be heard soon
after it came in. `LiveFeed` ([live_feed.py](live_feed.py)) sits between such a source and the
feed of the session, and makes one stream without gaps of it:

- **The start is on silence.** The session hands the members 100 ms of silence and sends one
  shared `START` as soon as their clocks allow (without the long lead of a cold group). The
  audio of the source only gets a place once that timeline runs. When a member can only start
  later than asked, all of them are flushed and get new silence for the next `START`, as each
  lost what it had already taken.
- **Silence fills every gap**, so the timeline never runs dry, and a source that plays on after a
  pause needs no new `START`.

To the rest of the session it is an ordinary source: joining, leaving, announcements and the
devices of a set work the same.

Most sources only say what to play. `UntimedLiveFeed` plays their audio as it comes in, each part
of it the same short time (the lead) after it came:

- **The lead** is `AIRPLAY_LIVE_SOLO_LEAD_MS` for one member, `AIRPLAY_LIVE_LEAD_MS` for a group
  and `AIRPLAY_LIVE_LEAD_BUFFERED_MS` when a member streams buffered, which needs its audio
  sooner. A deeper receiver queue that is set for a member (the `buffer_depth` setting) counts
  as the lead when it is longer, so its audio is there to fill that queue. Automatic only counts
  for a device that has a depth in `AIRPLAY_BUFFER_DEPTH_DEFAULTS`. A member that a sync
  adjustment has play earlier needs its audio that much sooner. The lead follows the members of
  the moment.
- **The source is opened late**: when the audio it gives is heard a lead later, so nothing of it
  waits for the start. The start waits until the server hands over the first of it, so a source
  that refuses or fails before that fails the start. For most sources that is no proof of audio:
  the server inserts silence while they have none. A source that can run ahead gets no head start
  (`keeps_live_source_reserve`), as that would add to the delay for good.
- **The reserve is kept.** What is fed but not heard yet covers a source that stalls. A clock of
  the source that is slightly off and a small loss of audio are steered out with
  `DriftResampler`, by at most 0.05%, in both directions. Once less than
  `AIRPLAY_LIVE_MIN_RESERVE_MS` is left (`AIRPLAY_LIVE_MIN_RESERVE_BUFFERED_MS` with a buffered
  member, and more with a sync adjustment), silence brings it back to the lead at once: a
  receiver that is fed too late drops audio for as long as that lasts.
- **Audio is never left out.** A source that was held up for longer than the reserve and then
  catches up plays that much later from there on. Steering takes it back slowly, by up to 30 ms
  a minute, and silence of the source at once: while the reserve is over the lead, silence is
  left out, such as what the server inserted while the source was held up.

A source can also tell when each part of its audio has to be heard, as the AirPlay Receiver does
for the device that sends to it (`gives_play_times`, see
[Live Sources](../../controllers/streams/README.md#live-sources)). `TimedLiveFeed` has the members
play it at those times, in step with the other speakers and the picture of that device:

- **The source is read from the start.** The first audio comes in at its play time, and what was
  due before the timeline runs is left out. While the source gives nothing, the members are kept
  `AIRPLAY_LIVE_LEAD_MS` ahead with silence (`AIRPLAY_LIVE_LEAD_BUFFERED_MS` when one streams
  buffered, and more when a sync adjustment has one play earlier).
- **Each part goes to its play time.** `LiveTimeline` (`helpers/live_timeline.py`) compares it
  with where the fed audio ends. Within 20 ms it follows on, and `DriftResampler` steers out
  the difference between the two clocks, by at most 0.05%. Further off, silence fills the gap
  or the audio that is too late is skipped.
- **A source that comes too late plays later.** A source can yield its audio with less lead
  (`LiveTiming.max_lead`) than the members are kept ahead, as the AirPlay Receiver does at a large
  lip sync correction for a member with a large sync adjustment. All members then play it later
  by what is missing.
- **A flush of the source** (a skip, a seek or a pause at the sender) drops what is queued for the
  members and has them start again on silence. It is a [re-sync](#live-source-re-sync) of the
  player, so it takes turns with a change of the group, and one that fails stops the player.

The protocol of the player that leads the group decides: under a leader that does not follow play
times the source plays as it arrives.

### Lost Stream Recovery

When the binary of a playing player exits unexpectedly, a group member leaves its group and
gets a bounded re-join (`schedule_group_rejoin()`, on `AIRPLAY_REJOIN_ATTEMPT_DELAYS`). A
stream that never connected leaves its group the same way but lines up no re-join of its own,
so a re-join attempt whose stream fails counts as an attempt and the backoff moves on. A member of
a group player that fails its first join of a session does line one up: the group keeps it as a
member, and a device that is just back on the network can still refuse a connection. A set
is back only once all of its speakers play in the group's session. A leader hands its group over
through `players.handle_session_leader_loss`, to another member where it can; a leader whose
receiver another sender took leaves its group directly. A solo player that played its
own queue asks the queue to restart where it played (`player_queues.restart_lost_flow_stream()`);
the queue skips that once a command halted or moved it on, or when it restarted too often
already, and a restart that fails leaves the player idle. Neither happens for a stream that ended
cleanly or was superseded, nor after another sender or source took the receiver over
(`[STATUS] receiver_closed`, `device-prevent-playback`).

A device that leaves the network loses its re-join, also one that runs: its goodbye only counts once
it stayed away for a few seconds, which for a device that restarts is about when the first attempt
starts. A sync group adds it again once it is back. So a member of a group player that is detached
takes itself out of the group of its leader, under the lock of the group player: to that one it is
no member that left by itself then. One that leads first hands over what the group plays in the same
way as above, also when it plays through its Sendspin bridge. A player synced by hand stays with its
leader instead, as no group player adds it again.

## DACP (Digital Audio Control Protocol)

### Purpose

DACP allows AirPlay devices to send remote control commands back to Music Assistant while streaming is active. This enables:
- Using physical buttons on devices (e.g., Apple TV remote)
- Volume control from the device
- Play/pause/next/previous commands
- Shuffle toggle
- Source switching detection

### DACP Server

The provider registers a MDNS service `_dacp._tcp.local.` (in `handle_async_init()` method in [provider.py](provider.py)) and runs a TCP server to receive HTTP requests from devices.

### Active-Remote ID

Each streaming session generates an `active_remote_id` (via `generate_active_remote_id()` in [helpers.py](helpers.py)) from the player's MAC address. This ID is:
- Passed to the CLI binary
- Sent to the device during streaming
- Used to match incoming DACP requests to the correct player

### Supported DACP Commands

Handled in `_handle_dacp_request()` in [provider.py](provider.py):

| DACP Path | Action |
|-----------|--------|
| `/ctrl-int/1/nextitem` | Skip to next track |
| `/ctrl-int/1/previtem` | Go to previous track |
| `/ctrl-int/1/play` | Resume playback |
| `/ctrl-int/1/pause` | Pause playback |
| `/ctrl-int/1/playpause` | Toggle play/pause |
| `/ctrl-int/1/stop` | Stop playback |
| `/ctrl-int/1/volumeup` | Increase volume |
| `/ctrl-int/1/volumedown` | Decrease volume |
| `/ctrl-int/1/shuffle_songs` | Toggle shuffle |
| `dmcp.device-volume=X` | Volume changed at the device, or muted there (`-144`) |
| `device-prevent-playback=1` | Device switched to another source or powered off |
| `device-prevent-playback=0` | Device ready for playback again |

### Receiver Controls

An Apple receiver (a HomePod, an Apple TV, a HomeView, the card for it in an iPhone's Control Center) shows the buttons the sender says it supports. The binary tells it over MediaRemote and reports what it sends on stdout: `[EVENT] remote command=<play|pause|play_pause|stop|next|previous>`, `seek position_ms=<ms>` for scrubbing, `skip interval_ms=<signed ms>` for a Siri skip forward or back, and `shuffle enabled=<0|1>` and `repeat mode=<off|one|all>` for the state a tap on shuffle or repeat asks for. `handle_remote_command()` in [provider.py](provider.py) acts on these like on the DACP commands above, on the player whose playback they control: the one the Sendspin bridge names while it streams, else the player of the protocol (a speaker of a set acts for its set).

`CONTROLS=<names>` on the command pipe tells the binary which of `play`, `pause`, `stop`, `next`, `previous`, `seek`, `shuffle` and `repeat` to offer (`get_remote_controls()`). A queue offers play and pause, next and previous when it holds more than one item (an Apple TV always gets them, as its own Now Playing panel keeps the first list of a session), seek within an item with a known length, and shuffle and repeat where Music Assistant's own player offers them: not for radio or an audio source, nor for a queue that orders itself (a dynamic queue). A source offers what its flags allow (`can_play_pause`, `can_next_previous`, `can_seek`, `can_shuffle`, `can_repeat`, and play also for a source Music Assistant can start again). Where what plays cannot be paused, such a source or radio, stop takes the place of pause: a receiver shows one of the two. While shuffle and repeat are offered, `SHUFFLE=<0|1>` and `REPEAT=<off|one|all>` tell the state of what plays (a repeat mode a source does not name shows as off). A tap does not change that state on the receiver: Music Assistant acts on it, and the button follows once the new state is sent. The list and the state go out when the connection is set up, again whenever they change after a player or queue update, and ride along with a now-playing push whenever they changed since they were last sent: an Apple TV's own Now Playing panel keeps the list of the first now-playing push for the whole session, whichever path gets there first, and never shows shuffle and repeat, while its Music app, an iPhone and a HomeView follow the later changes.

A receiver can echo a command Music Assistant just sent, so play and play/pause are not acted on while Music Assistant's own stream to it starts. A stop is always acted on. MediaRemote also re-sends a command it sees unfulfilled at about 10 Hz, a stop about every 200 ms for as long as playback goes on, and an Apple TV sends one press of repeat as four of the same command about 105 ms apart: a command repeated within a short window counts once (two seconds for next/previous and stop, half a second for the others), but a seek to another position, or a shuffle or repeat asking another state, is a new command, and every skip counts.

The binary names the Music Assistant iOS app as the app that plays (`--client-app-id`): an iPhone opens it when its Control Center card for the receiver is tapped, and opens nothing where it is not installed.

### Volume Ownership

An AirPlay volume command sets the receiver's own volume, and that level stays behind on the device after the session ends. Music Assistant therefore only sends one when nothing else owns the volume of this output: on a device that is also reachable through a native provider or another protocol (a Sonos speaker, an AV receiver), the stream simply plays at the level the device is already set to, and volume stays with that provider.

A volume is still sent when the AirPlay output itself is the resolved volume control, and when a mute has to travel with the stream.

A WiiM, a Bose SoundTouch or a generic LinkPlay speaker such as an Edifier MS50A can set a level of its own when a session starts without one: an Edifier returns to the level it had when it last left AirPlay, which is 100% after a power cut. While the protocol of its own provider owns the volume, its session therefore starts with the level that protocol had before connecting, sent once more after 2 seconds. That protocol reads the level of its device afresh first (waiting up to 1 second), as a generic LinkPlay speaker is only polled every 30 seconds and may have been turned down on the device itself since. The level goes out as it sits on the device's AirPlay scale (`AIRPLAY_NATIVE_START_VOLUME_PROVIDERS`): on a WiiM or an Edifier a whole percent is the border between two of its levels, of which it mostly takes the higher one, so its level is sent just below that.

### Volume Scale

An AirPlay volume is a dB value from -30 to 0. A level of 0 to 100 is spread evenly over it (0.3 dB per point), and level 0 is sent as a mute. A Samsung receiver reads the value as linear amplitude instead, both when it is sent a volume and when it reports one: -24 dB, which is 20 on the even scale, puts it on its level 3. Its levels are therefore converted, so the level in Music Assistant is the one the device itself shows. A level goes out through `volume_command` of the AirPlay player and a report comes in through its `level_from_airplay_volume`. The last level of every receiver is stored on the even scale (`stored_volume`), so for a Samsung it is converted when it is stored and when it is read.

### Smooth Volume Transitions

An AirPlay player declares `SMOOTH_VOLUME`, so the players controller can glide a user's volume change on it as a series of levels (see [Smooth Volume Transitions](../../controllers/players/README.md#smooth-volume-transitions)). Each level goes to every speaker the player is heard on: both speakers of a stereo pair, the HomePods of a home theater set. An Apple TV, HomePod or HomeView always offers the setting, but its volume only glides while Music Assistant streams to it, also through the Sendspin bridge (`can_glide_volume`). Without a stream a level goes over its control connection, which can take seconds to confirm it.

### Volume Feedback

Devices can report their own volume changes back over DACP; Music Assistant applies them unless `ignore_volume` is set, and sets that level on the device over AirPlay whichever control owns the volume: a Sonos holds a change made with its own controls (app, buttons, its API) until the sender sets it. The level goes back exactly as reported (`VOLUME_DB`), because a level rounded to a whole percent can move a device a step on its own scale. The DACP volume reports of Apple devices are always ignored: a HomePod holds its reports back for 5 seconds for every connected sender whose DACP service it can not find, such as the control connection, so an old level can arrive long after a newer one.

The volume of a HomePod or HomeView is followed over its control connection (MRP) instead, idle and while it plays from Music Assistant. That is the volume the stream plays at, and its reports arrive in order. They are only taken over, never sent back to the device, and a 0 never mutes the player. A home theater set is followed, and set while it is idle, through the control connection to one of its HomePods (see [Home Theater Sets](#home-theater-sets)). On an Apple TV outside a set the native volume is separate from the one of the stream, and is ignored while it plays from Music Assistant.

A receiver also echoes back every level it is handed, and an echo that arrives after the next level was sent would be read as the user reaching for the volume and written straight back to the device. Reports are therefore ignored for a short window after Music Assistant sends a volume itself, and for the whole span of an announcement.

**Config option**: `ignore_volume` (default: `False`)
- Useful when device volume reports are unreliable
- On a HomePod or a home theater set it ignores the reports that arrive while it plays from Music Assistant

### Device Source Switching

When `device-prevent-playback=1` is received:
- User switched the device to another input source
- Device is powered off
- Streaming session removes the player from the active session

It only counts once playback on the stream has started. A Denon AVR-X2700H and a Sonos Port also
send it, with a `0` right behind it, while a session is set up: the Port when it still holds the
session it lost the network on. A source that is chosen on the device in that short time is
therefore not noticed.

## External CLI Binaries

### Why External Binaries?

Python is not suitable for real-time audio streaming with precise timing requirements. The AirPlay protocols (especially AirPlay 2) require:
- Accurate NTP timestamp handling
- Real-time RTP packet transmission
- Low-latency audio buffering
- Precise synchronization across multiple devices

Therefore, the provider uses C-based CLI binaries for the actual streaming.

### Binary Selection

A single `cliairplay-<platform>-<arch>` binary handles both protocols; the
provider selects it based on:
- **Platform**: Linux, macOS
- **Architecture**: x86_64, arm64, aarch64

The protocol (RAOP or AirPlay 2) is chosen at runtime via the `--protocol`
flag. Binaries are located in the [bin/](bin/) directory and validated on first use.

The executables are not stored in this source repository or its Python packages.
Official Linux container builds download the pinned, architecture-specific asset
from the [airplay-cli releases](https://github.com/music-assistant/airplay-cli/releases)
and verify it against that release's `SHA256SUMS`. For local source development,
`scripts/setup.sh` downloads and verifies the same pinned asset when it is absent.

### Binary Communication

**Input** (stdin):
- A single persistent PCM stream for the whole CLI lifetime: s16le for 16-bit,
  raw s32le for 24-bit (the binary truncates 32→24 internally when
  `--bitdepth 24` is passed). The binary reads stdin into one ring buffer.
- May be written eagerly, ahead of the scheduled start; byte 0 maps to the
  sample audible at the start instant. A seek/next flushes the ring in place and
  refills it — the stdin connection is never closed between tracks (only the
  per-seek ffmpeg feeding it is restarted).
- What MA writes itself (the Sendspin bridge) is not held in a write buffer of
  ours: a write returns once its audio is in the pipe. A binary parked in standby
  reads no stdin and a flush can only clear what reached the binary, so a standby
  or flush first sees all written audio through, which then takes one write at most.

**Commands** (named pipe):
- Interactive commands sent via `AsyncNamedPipeWriter`
- `ACTION=START` + `START_UNIX_MS=<t>` anchors/re-anchors playback;
  `ACTION=FLUSH` flushes the live stream in place (acknowledged by
  `[STATUS] flushed`) so the same stdin can be refilled for a seek/next
- Examples: `ACTION=PLAY`, `ACTION=PAUSE`, `VOLUME=50`, `TITLE=Song Name`
- `CONTROLS=<names>` sets the controls the receiver offers, `SHUFFLE=` and
  `REPEAT=` the state of its shuffle and repeat buttons (see
  [Receiver Controls](#receiver-controls))
- MA creates the pipe and sends text metadata immediately after process start;
  timeline-anchored metadata and artwork are refreshed once the receiver connects

**Output** (stderr):
- Normalized `[STATUS]` messages (connected/playing/paused/flushed/audio/eof), logs
  and errors. `[STATUS] audio` is a one-shot per start cycle (re-armed by each
  FLUSH) reporting the first stdin bytes arriving; MA anchors START only after it

**Output** (stdout):
- `[STATUS] latency ...` line with the effective lead and the device's
  reported buffering window (parsed by `_stdout_reader()` for diagnostics)
- `[EVENT] remote command=...` lines with the commands of the receiver
  (see [Receiver Controls](#receiver-controls))

The provider monitors stderr in a separate task (`_stderr_reader()` in [stream.py](stream.py)) to:
- Update player state
- Detect connection completion
- Handle errors and packet loss
- Track elapsed time

## Start Timing and Synchronization

The provider never handles NTP fixed-point formats: playback is anchored over
the command pipe. `START_UNIX_MS` is a plain unix epoch millisecond meaning
"**the first pending stdin sample is audible exactly at this instant**" on every
protocol path (RAOP, AirPlay 2 RAOP-compat and native).

1. Start every CLI and wait until every group member reports connected
2. Wire each member's ffmpeg into its persistent stdin and begin feeding PCM.
   The source's own first bytes are waited for first (up to
   `AIRPLAY_FEED_START_TIMEOUT`, 25 s, because a seek can land seconds ahead of
   what the source has produced), and only then does each member get its 5 s
   budget to confirm the feed flowing (`[STATUS] audio`)
3. Send one shared `START` (now + 400 ms solo / 500 ms warm group / 2500 ms cold
   group, see `AIRPLAY_COLD_GROUP_START_LEAD_MS`) to every member; readiness is
   event-confirmed so a warm anchor covers only the receiver re-anchor, and the
   binary bursts the receiver pre-fill from START. A cold group whose members
   all stream buffered sends a far-out `START` first
   (`AIRPLAY_ANCHOR_SEAT_LEAD_MS`) and only commands this instant once every
   member has accepted that one: audio sent before a re-`START` is skipped on
   that member, leaving it ahead of the group. A live source starts on silence
   instead, without the lead of a cold group (see [Live Sources](#live-sources))
4. **Warm seek / next-track / grouped resume** reuse the live connections: MA
   stops feeding old audio, kills the per-seek ffmpeg (never the persistent
   stdin), sends `ACTION=FLUSH` to every member and awaits `[STATUS] flushed`,
   then feeds a fresh ffmpeg into the same stdin, awaits `[STATUS] audio` and
   sends one shared `START`. That `START` gives every member the full start lead on
   its own instant, so a positive `sync_adjust`, which commands that member earlier,
   moves the shared instant out by as much.
   Standby keeps each protocol connection alive for the same flush-refill resume.
   The park is sent with `STANDBY_TIMEOUT_MS` set to the pause timeout plus 90 s,
   so the binary's own 120 s idle timeout never ends a park before the pause
   timeout stops it.
   A flow that ends because it is being superseded leaves the stdin open for the
   replacement rather than closing it, since closing it ends the stream for good.
   The EOF is sent anyway once the queue stops loading that replacement, or at
   `AIRPLAY_REPLACEMENT_EOF_TIMEOUT` at the latest, so a transition that failed
   still lets the binary play out and the player report idle
5. Sendspin starts ride the same persistent-stdin flush-refill (cold connect +
   `START`, warm `FLUSH` + `START`) instead of a cold reconnect. They anchor as
   a join, so the binary reports the instant it really scheduled and the bridge
   maps the group's audio onto that instant rather than the one it asked for
6. Per-player `sync_adjust` config allows fine-tuning (+/- milliseconds)

### Shared PTP Clock Daemon

Native AirPlay 2 receivers that advertise `SupportsPTP` are timed via PTP
(IEEE 1588/gPTP). Only one process per host can bind the privileged PTP ports
(UDP 319/320) and every receiver in a sync group must lock to the same
grandmaster, so a server runs **one** `cliairplay --ptp-daemon`: the shared
`PtpDaemon`. A provider that needs it acquires it at setup and releases it at
unload. It runs while anyone holds it and is restarted once if it crashes, and
also when a holder needs it on another network address. Every start and stop
happens under one lock, so there is never a second daemon, nor one that nobody
holds. AirPlay 2-capable streams are started with `--ptp-shared` once the daemon
reports it is serving, attaching them to its elected clock via shared memory. A
sync group resolves that choice once and applies it to every member,
so a group never mixes members on the shared clock with members off it.

Sendspin-bridged players hold the same line across their Sendspin group. Their
processes are spawned independently and can outlive several tracks, so a bridge
adopts the choice a live group member is already running with and only asks the
daemon when the group has no such member. That keeps members which start minutes
apart, or which keep a warm process across a track change, on one clock.

The official Music Assistant container runs as root, allowing the daemon to bind
these ports. A custom container running Music Assistant as a non-root user must
grant the binary `CAP_NET_BIND_SERVICE` (for example,
`setcap cap_net_bind_service=+ep <path-to-cliairplay>`) and retain that capability
in the container's bounding set. UDP 319/320 must also be free on the container's
network namespace.

A holder can ask the daemon to stand in for nqptp as well (`--nqptp-compat`), so a
shairport-sync on the same host can receive AirPlay 2 without a second program on
those ports. That also takes UDP 9000. When only that port is in use, the daemon does
without that part and playback to AirPlay speakers keeps its clock. A real nqptp on
the host holds all three ports, so the daemon cannot bind next to it.

If the daemon cannot bind, the provider logs a warning and native AirPlay 2
streams fall back to NTP timing. Playback keeps working, but native AirPlay 2
multi-room sync may be degraded.

After connect, the binary reports the effective lead and the device's
buffering window on stdout (`[STATUS] latency lead_ms=... device_min_frames=...
device_max_frames=...`), which the stream parses and logs for diagnostics.

## Protocol Roles

The provider uses a shared AirPlay streaming base with separate protocol models. Each
AirPlay protocol is attached to the player of its device; the role it reports is fixed at
attach.

### Native (`AirPlayControlPlayer`)
- **Devices**: Apple TV, HomePod
- **Reason**: These devices have a native control and playback-monitoring plane
  (Companion/MRP) Music Assistant can use
- **Behavior**: The AirPlay protocol is the device's own protocol, with external
  playback monitoring and native controls when the device advertises them

### Audio (`GenericAirPlayPlayer`)
- **Devices**: All other AirPlay receivers
- **Reason**: AirPlay is just one output protocol among many for these devices (often supporting Chromecast, DLNA, etc.)
- **Behavior**: Joins the player of the same device when another protocol of it is attached, else gets a player of its own
- **Example**: A Sonos speaker supporting both AirPlay and Chromecast will appear as a single "Sonos" player with selectable output protocols

**Detection**: [provider.py](provider.py) selects `AirPlayControlPlayer` for
Apple TV and HomePod devices (`is_apple_device`); all other endpoints use
`GenericAirPlayPlayer`. The model is decided from the device's own identity
only and never changes for an attached protocol: the model determines the
role the protocol reports, which decides how it is combined with the other
protocols of the device. Unlike the separate Companion/MRP mDNS records, the identity is
always available in the very record that creates the player, so the decision
cannot vary with discovery timing. Which control features are offered on a
control-capable player is then decided from the advertised capabilities
(pairable Companion, native MRP service, or AirPlay MRP tunnel), degrading
gracefully when a device does not advertise them.

### Independent device control

Control-capable receivers keep AirPlay streaming separate from their monitoring
and control connections:

- **Companion** tracks power state and controls wake, power, native playback,
  and volume independently of Music Assistant streaming.
- **AirPlay MRP tunnel** tracks external playback, including the active app,
  metadata, elapsed time, and transport state.
- **HomePod MRP tunnel** of an Apple TV that carries a home theater set tracks and
  controls the volume of the set on one of its HomePods (see
  [Home Theater Sets](#home-theater-sets)).
- Music Assistant explicitly wakes a sleeping device before starting or
  resuming an AirPlay stream.
- AirPlay streaming, Companion control, and MRP playback monitoring keep
  independent pairing credentials. This lets pyatv retain the complete
  accessory identity required by MRP without changing the streaming identity.
  A failed MRP monitor does not interrupt a healthy Companion connection, and
  vice versa.

Apple TV models generally expose pairable Companion and an AirPlay MRP tunnel.
Current HomePod firmware advertises Companion without a PIN-pairing path, so
Companion power/wake control is not available; HomePods instead use AirPlay's
transient MRP tunnel with no PIN or persisted credentials. A HomeView refuses the
transient tunnel and shows no PIN for an MRP pairing, so its tunnel reuses the HAP
keys of the streaming pairing (converted to pyatv's format, with the `psi` TXT value
as the accessory identifier, or `pi` when there is no `psi`); without a streaming
pairing it is not monitored.
Third-party receivers remain audio protocols regardless of advertised control
capabilities, which keeps the way they are combined with the other protocols of
the device stable.

**For more details on output protocols and protocol linking**, see the [Player Controller README](../../controllers/players/README.md), which explains:
- How the protocols of one physical device are attached to one player
- Protocol selection and device identifier matching

## Configuration Options

### Protocol Selection
- **`streaming_mode`**: Advanced per-player pin of the protocol/timing lane (default: Automatic). Options are offered per advertised capability; route selection is otherwise fully automatic (the binary resolves it from the mDNS TXT). Only ever written by the user; a conclusively failing automatic route is reported in the log, never switched away from

### General
- **`password`**: Device password, stored encrypted (hidden). It is entered through the player's setup flow, not the settings form: a device that announces password protection without one stored - or that rejects the stored one - is marked as needing setup, which offers the password step again
- **`ignore_volume`**: Ignore device volume reports (default: false)
- **`sync_adjust`**: Per-player audio synchronization delay correction in milliseconds (default: 0; positive = play earlier, e.g. to compensate for a TV/AV receiver that adds latency). The playback lead is handled automatically by the binary.
- **`buffer_depth`**: Advanced per-player override of how much audio the receiver keeps queued ahead of playback, in milliseconds. Defaults to the depth the device's family needs, or Automatic when no family matches; Automatic resolves through that same table at stream time, so it never downgrades an affected device. Receivers whose internal pipeline starves at the shallow default render nothing behind an otherwise healthy session, and deepening their queue is what makes them play. Applies to the AirPlay 2 route only - a player forced to RAOP keeps the binary's own depth. The cost is the delay under Known Issues below

The troubleshooter of a player that plays through AirPlay offers `sync_adjust` for a player that is out of sync, for the user to set, and on the AirPlay 2 route the next deeper `buffer_depth` (Automatic counts as the 600 ms the binary queues) for one that is silent or drops out while it shows playing. After the device (or a speaker of its set) did not answer the PTP clock of a stream in the streaming mode it still has, until a later stream gets its clock, it offers the `streaming_mode` for the user to pick instead, as no buffer helps a device that does not follow the clock.

### Pairing
- **`raop_credentials`**: Stored RAOP pairing credentials (hidden)
- **`airplay_credentials`**: Stored AirPlay 2 pairing credentials (hidden)
- **`companion_credentials`**: Stored Companion credentials (hidden and paired
  separately)
- **`mrp_credentials`**: Stored AirPlay-tunneled MRP credentials (hidden;
  transient MRP requires none)
- **`native_mrp_credentials`**: Stored native MRP credentials (hidden)

## Known Issues

### Limitations

1. **DACP remote control**: Only active while streaming; controlled devices use
   Companion/MRP for idle and external playback control
2. **Pause while synced**: Parks the whole session instead of pausing members
   individually, so they can resume sample-aligned; a member that has lost its
   connection falls back to stop. The park belongs to the session rather than to
   the group membership, so breaking up a paused group leaves the remaining
   player parked, and only a queue-driven re-anchor revives it. A paused live
   source (such as Spotify Connect) parks the session the same way, for a single
   speaker too (`hold()`), so the speaker stays connected until it plays on or
   the pause timeout stops it
3. **HomePod power control**: Current HomePod firmware does not advertise
   Companion PIN pairing, so explicit power/wake control is unavailable
4. **Apple TV artwork for non-public images**: Cover art only reachable through
   the imageproxy (e.g. filesystem-provider images with no public URL) does not
   currently render on the Apple TV's now-playing screen, while externally-hosted
   art does
5. **Warm boundaries wait for the queued audio** (native AirPlay 2): Pause, seek
   and track changes leave the audio the receiver already holds in place, so it
   renders that first and `buffer_depth` is also the delay before the boundary
   is heard. Dropping the queue instead produced audible noise bursts (measured
   on Apple receivers), so keeping it is an accepted trade-off. It is most
   noticeable on pause, where playback is expected to stop at once. On a
   receiver that needs a deep queue to render at all, the delay cannot be tuned
   away without silencing it. A seek in a live source is heard once its short
   delay has passed (see [Live Source Re-sync](#live-source-re-sync))

## Development Notes

### Testing CLI Binaries

The binary can be validated with a test command:
- **cliairplay**: `cliairplay --check` (should output "cliairplay check")

### Adding New CLI Commands

To add a new command to the CLI binary:
1. Update the cliairplay binary source code (external repository)
2. Handle the command in `send_cli_command()` in [stream.py](stream.py)
3. Send command via named pipe: `await stream.send_cli_command("YOUR_COMMAND=value")`

### Debugging Streaming Issues

Enable verbose logging in Music Assistant to see:
- CLI binary arguments
- stderr output from binaries
- DACP requests
- Connection state changes
- Packet loss warnings

## Credits

- **libraop**: foundation for the cliairplay binary (RAOP + AirPlay 2) - https://github.com/music-assistant/libraop
- **OwnTone**: reference for the AirPlay 2 / HAP implementation - https://github.com/OwnTone
- **pyatv**: Apple Companion and MRP implementation - https://github.com/postlund/pyatv

## Sendspin Bridge

AirPlay players can be bridged to the Sendspin protocol, enabling cross-protocol grouping between AirPlay devices and native Sendspin players.

### How It Works

When the Sendspin provider is enabled, an AirPlay player is registered as an external Sendspin client while its AirPlay connection carries the Sendspin output of its player (a squeezelite connection of the same speaker comes first; see the bridge section of the Sendspin README):

1. **Registration**: The bridge registers the AirPlay player with the Sendspin server using the device's MAC address as the `client_id`
2. **Protocol Linking**: The bridge's Sendspin protocol rides on the AirPlay protocol, so the player controller attaches it to the player the AirPlay protocol belongs to
3. **Audio Flow**: When grouped, Sendspin handles timing and synchronization while AirPlay streams the audio

```
┌─────────────────────┐     ┌─────────────────────┐
│   SendspinPlayer    │◀───▶│   AirPlayPlayer     │
│  (protocol linked)  │     │                     │
└─────────┬───────────┘     └──────────┬──────────┘
          │                            │
          │ rides on the AirPlay protocol
          │                            │
┌─────────▼───────────┐     ┌──────────▼──────────┐
│ Sendspin PushStream │────▶│ AirPlayBridgeRole   │
│  (timing/sync)      │     │      │              │
└─────────────────────┘     │      ▼              │
                            │ AirPlay CLI Process │
                            └─────────────────────┘
```

### Architecture

The bridge consists of:

- **`AirPlayBridgeRole`**: A custom Sendspin role that receives audio chunks from PushStream
- **`SendspinAirPlayBridge`**: Manages the bridge for a single AirPlay player
- **`_BridgeTransport`**: The stream the bridge feeds one AirPlay device: the player itself, or
  each speaker and the Apple TV of a home theater set, each with its own anchor and writer
- **`SendspinBridgeManager`**: Manages bridges for all AirPlay players

### Audio format

The role lists the PCM formats the CLI takes for all devices the player is heard on (`AirPlayPlayer.stream_pcm_formats` of the player itself, or of the HomePods of its set; the Apple TV of a set is not heard): 24-bit at each sample rate they all list while 24-bit playback is on, else (and for AAC) 44.1 kHz / 16-bit. The list is read again whenever Sendspin asks for it, so the formats of a receiver probed after the bridge registered and a changed 24-bit setting count from the next session on. Sendspin picks one of them for each session, as it does for a native player that follows the sample rate of what it plays, and hands the role a 24-bit sample in 32 bits, which is what the CLI takes at 24-bit. Every device of the bridge is fed that one format; a kept CLI only takes the next stream in the format and the codec it was started with, so a session in another one starts it over.

### Start leads

Sendspin schedules the first chunk of a stream as far ahead of now as the lead the bridge reports, and each device is anchored on that chunk. A lead shorter than what an anchor needs cuts the start of every new item on that device.

- **Cold start**: a fresh CLI connects and anchors as a late joiner, no closer than `AIRPLAY_LATE_JOIN_MIN_HEADROOM_MS`, the floor for a joiner without a readiness projection: the lead is reported before any projection exists. So the bridge reports `BRIDGE_COLD_START_LEAD_MS`: that floor plus the connect budget.
- **Warm restart** (a seek or next on a connected CLI, or the resume after a pause): the CLI is flushed and re-anchored with one `START` on its locked clock, like a warm native group start, no closer than `AIRPLAY_GROUP_START_LEAD_MS`. A realtime stream first plays out the audio it queued, so it anchors no closer than its warm lead plus `AIRPLAY_SPLICE_LEAD_MARGIN_MS`, and a negative sync offset commands the device earlier and adds to that. The bridge reports that anchor lead plus `BRIDGE_REPLACE_MARGIN_MS` for the flush and the command (`_BridgeTransport.warm_start_lead_ms`).

Beside that lead the bridge reports the least it has to be ahead for the rest of the stream (`BRIDGE_MIN_BUFFER_MS`, `_BridgeTransport.min_buffer_ms`), which is all Sendspin keeps to on a live source, so the whole group hears a line-in or a radio station that much later. It is what a native stream gives a live source on a buffered route, and more for a deeper `buffer_depth` or a negative sync offset.

A bridge that plays on several devices reports what its most demanding speaker needs; the device of a set joins after its speakers and never holds them up. Sendspin also cuts no closer than this lead, so it follows the CLIs while a stream plays: the cold lead again whenever one of them starts over.

A pause on a Sendspin player that ends its stream for it (`SendspinPlayer.hold()`) parks the CLIs with a standby, as a native pause does, so the resume is a warm restart: the audio still queued for the CLI is dropped, what was already written is seen through to the binary before the standby (`AirPlayStream.standby`), and a speaker that is not connected, is still starting or misses the standby is stopped instead. The stop that ends a pause does not always reach the bridge, so without a resume the bridge tears the parked CLIs down by itself once the pause timeout has passed.

### Replacing audio sent ahead

A Sendspin group can replace audio it sent ahead from a timestamp on while the audio before it plays on: an announcement is mixed into the music, or the items coming up changed. Sendspin delivers the audio again from that timestamp, and the bridge takes that clear (`BridgePlayerRole.take_timed_clears`), which is what lets a group with AirPlay speakers have an announcement mixed into its music, in sync on every member.

The bridge writes up to `MAX_DEVICE_BUFFER_SECONDS` ahead into each CLI, so the cut usually lies in audio the binary already holds. Each transport drops what is still in its own queue from the cut on and, when the cut lies before its write position, has the binary give back the rest with its `REPLACE` command (`AirPlayStream.replace_written_audio`): the tail to take back, and all the process was ever written, counted where the bytes are handed to stdin and read at the moment of the cut. That count tells the binary where the tail ends whichever of the command and the audio it reads first. The write position moves back to the cut and the writer goes on from there without waiting for the answer. Every device of a set gets its own command, with its own counts.

The binary answers a command with a line that names none, so one command at a time waits for its answer. A command that is still waiting its turn when the stream is flushed or started again (a seek, a next track) is dropped: its counts are of audio the flush emptied, and the binary would take the tail for audio it sent already and drop as much from the audio of the new anchor.

Audio the binary sent to the receiver already cannot be given back. How far ahead of the audible position that is, is the delivery lead of the stream (`AirPlayStream.delivery_lead_ms`, also what a native announcement is timed on): the playback lead plus what libraop adds on the RAOP routes, and the queue depth of a native realtime stream. A buffered stream reports no depth: it fills the buffer its receiver reported up to a margin, and without a reported one the standard buffer up to that margin, or the queue depth the binary was started with when that is deeper. The bridge reports the delivery lead to Sendspin with a margin for the command as its replace lead, and a session cuts no closer. A cut that still comes late leaves the part that was sent playing as it was (the binary keeps the rest in place, and the bridge logs it). A binary that refuses the command, or does not answer it within `AIRPLAY_REPLACE_ANSWER_TIMEOUT` because it does not know it, plays the audio written since late, so that transport starts over mid-stream, as after a lost transport.

A bridged player that is addressed on its own keeps the announcement of its AirPlay protocol (above): the binary mixes the clip in at the point it sends audio, which needs no cut and starts sooner.

### Transport Loss

The CLI accepts and discards audio once its process is gone, so a lost transport is only visible on the `AirPlayStream` itself. The bridge checks it on every chunk: the dead stream is released and a fresh one is cold-started and re-anchored on the group's live timeline, so the speaker rejoins where the rest of the group is playing. The fresh stream starts on the audio the bridge still holds, from where a late joiner starts: the chunks Sendspin delivers run up to its whole buffer ahead of what the group plays, so the chunk that exposed the loss would start it that far ahead. A speaker that comes back into a set that plays starts the same way.

Giving up on a stream — a start that raised, a protocol that never became ready, or a transport that dropped again within `BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS` of a recovery — takes the speaker out of the Sendspin session; for a set, any of its speakers giving up takes the whole set out, while its Apple TV, and a speaker that came back while the set played and never joined, only leave the stream. Sendspin reports playback from the group's own state, and the protocol gives a player no way to report that it went silent, so a bridge that merely stopped feeding its speaker would hold the visible player on PLAYING for the rest of the stream. Leaving is what surfaces that silence: a shared group plays on without this speaker, a solo one stops. A speaker that leads a shared group does not leave it directly, as that would end the session for every member: it first hands playback over, through the group player (`on_session_leader_lost`, which passes the session to a member it still feeds) or, for an ad-hoc group, through the player controller, which removes the speaker and moves the queue to a remaining member. Both go through `players.handle_session_leader_loss`, the same method the native lost stream recovery uses. When the hand-over cannot run (the group lock stays held, it fails, or the group broke up meanwhile), the speaker leaves the session itself.

Leaving a shared group, or handing it over, schedules a bounded re-join through the ordinary `SendspinGroup.add_client`, on the delays in `BRIDGE_REJOIN_ATTEMPT_DELAYS`, so a speaker that was only briefly away comes back on its own, as a member of the group that played on. A bridge that gives up again within `BRIDGE_TRANSPORT_RECOVERY_GUARD_SECONDS` of being put back is left out for good — that is what keeps a device which cannot hold a connection from cycling in and out of the group, since re-joining re-runs the very start that just failed. The attempt is abandoned when the speaker has meanwhile been given a group or a stream of its own, is streaming outside the bridge, or the group it left no longer exists or no longer streams. A speaker missing from discovery is not re-joined but is looked for again on the next attempt, because a device that rebooted stays absent for a while after it starts answering. A solo bridge has nothing to re-join, since leaving is what stops it.

The lost stream recovery in `stream.py` only covers native AirPlay sessions — a bridged player's playback and group membership live on its Sendspin player, not on the AirPlay one.

### Stalled Receiver Clocks

A receiver that never answers the server's PTP clock renders silence. The bridge anchors anyway, which follows a native group start rather than a late joiner: a joiner is dropped because the session plays on without it, whereas here dropping would stop the speaker — and a stall is not evidence enough for that. The binary reports it as a diagnosis rather than a verdict (a receiver that begins probing late reports probing and then ready as usual) and re-arms that reporting on every `FLUSH` and `START`, while the server latches the last reading it parsed — `state=cold` lines carry no projection and are dropped. The re-armed report waits on the audio loop's next pass, which the flush ack ordinarily beats, so a warm re-anchor is reading the cycle before it. Nothing is lost by that: a flush leaves the receiver's clock alone, so the projection still describes the same acquisition and the anchor is right to sit past it whether or not that instant has arrived; for a receiver that is not answering, that reading is the only evidence there is. Nor is this the give-up case above: the transport is healthy, so the bridge stays in its Sendspin session and the stall reaches the user through the warning the binary's report raises once per stream, which names the device and the UDP ports to check.

The binary diagnoses a stall deliberately more slowly than it projects readiness (see `AIRPLAY_CLOCK_READY_TIMEOUT_MS`), so a cold start reads `UNREPORTED` and anchors without a projection; a stall is what a warm re-anchor sees. Either way the receiver has not probed, so the post-commit clock verification described under Late Join Support arms wherever the anchor clears the receiver queue depth, and holds the join's `started` ack until it gives up short of the commanded anchor — bounded by that anchor, and well inside `AIRPLAY_JOIN_START_ACK_TIMEOUT_MS`.

### Requirements

- Sendspin provider must be enabled
- AirPlay player must have a valid MAC address for protocol linking

### Files

| File | Description |
|------|-------------|
| `sendspin_bridge.py` | Bridge implementation for Sendspin to AirPlay integration |
