# Sendspin Player Provider

The Sendspin provider implements the [Sendspin Audio Protocol](https://github.com/Sendspin/spec), developed by the Open Home Foundation. It is the native playback protocol built into Music Assistant, providing synchronized audio playback across multiple clients.

## Overview

Sendspin enables:
- **Synchronized multi-room audio** with sample-accurate playback across devices
- **Per-player DSP processing** for individual equalizer and volume settings
- **Real-time metadata** including artwork, track info, and playback state
- **Bidirectional control** allowing clients to control playback

## Line-in sources

Besides its players, this provider delivers the inputs of Sendspin clients that
implement the [source role](https://github.com/Sendspin-Protocol/spec) (line-in,
turntable preamp, microphone, Bluetooth receiver) as Music Assistant audio
sources, playable on any player or group. `SendspinSources` in `sources.py`
implements them on the provider's own client connections.

### How it works

Every connected Sendspin client whose negotiated roles include the `source`
family shows up as one AudioSource under Live Inputs, unless the user disabled
its player or switched its Sendspin output off. The source role only
activates on paired connections, so an unpaired device never appears here.

When a user plays a source, the provider sends the client a
`server/command: start`. The client announces its native stream format,
streams timestamped encoded audio up to the server, and the Sendspin server
library decodes it back to PCM. The provider feeds that PCM into a clock
bridge (`aiosendspin.audio.AsrcSourceBridge`) and serves Music Assistant a
steady stream in the source's own format.

### Design notes

- **Output format.** A source's native format is only known once the
  client starts streaming, so the stream details wait for its first audio
  (falling back to 48 kHz / 24-bit / stereo when none arrives). The bridge
  keeps converting to that declared format when the source later restarts
  in another one, so the stream never changes format mid-play. A source
  wider than stereo sends its channels in the FLAC order, so the stream
  details name that layout for FFmpeg, whose default order for 3 and 4
  channels differs.
- **Clock bridge.** The client's capture clock (its ADC) and the consuming
  player's clock drift relative to each other, and capture timestamps can be
  gappy. The bridge holds some audio back for that and folds drift correction
  into a phase-continuous variable-rate resample (soxr). How much it holds is
  the *Delay of the input* setting of the device (`BRIDGE_LATENCY_MS`): the
  network of the device decides what it takes, and no player that plays the
  input can make up for what the bridge ran out of.
- **An even pace.** The bridge is read at playback speed, and each chunk has a
  play time, the moment it is due to be read, so a session plays the input with
  the same delay all the time (see
  [Live sources with play times](#live-sources-with-play-times)). When the
  server itself was held up, the stream first lets in the audio that waited and
  then catches up with those moments.
- **Silence-hold.** A real line-in goes silent when unplugged, it does not
  stop. The stream mirrors that: when source audio stops flowing (stream
  end, disconnect, client unavailable) it keeps playing silence rather
  than ending. After the source timeout, the stream ends. This intentionally
  differs from providers like Spotify Connect, which end the stream immediately
  on pause: those have an upstream transport state to mirror, a line-in does not.
- **Reconnect recovery.** A reconnect clears the client's start request, so the
  provider re-sends it. The existing Music Assistant stream remains open with
  silence and resumes live audio after the client reconnects and rebuilds its
  latency buffer, provided audio returns before the source timeout. Audio
  captured during the disconnect is lost. Recovery is scoped to reconnects: a
  client that reports itself unavailable also has its start request cleared, but
  announces nothing when it returns, so that stream runs out the source timeout
  instead.
- **Server-initiated streaming only.** Per the Sendspin spec, a source client
  must not stream until the server asks. Streaming starts on source selection
  and stops on unselection, so no bandwidth is spent while nobody listens.

### Autostart

Source clients report whether a signal is present on their input, and older
clients only when they advertise the `line_sense` feature. Per the spec the
server decides what to do with that, and this provider turns it into
playback: pick a target under the device's own settings and the source
starts there when a signal appears, and stops again
after the signal has been gone for a minute. The target list covers everything
that renders audio, groups and multi-channel players included, and a device
that is a player itself defaults to playing its own line-in.

Only transitions act, and the first report after a connect is recorded
without acting, so a restart with the needle already down starts nothing. A
source that is already streaming is never re-targeted, so moving it by hand
survives the next transition. Autostop also closes a gap that exists without
line-sense: a client keeps streaming silence after a record ends, so the
no-audio timeout never fires and the queue would otherwise sit
playing silence indefinitely.

Older devices without `line_sense` have no trigger to offer, so they get no
setting and stay manual.

## Speaker calibration

The provider can measure how far apart a set of speakers that play over Sendspin
arrive, from a phone that is walked past them, and set their Sendspin static delays
so they play together. `SendspinCalibration` in `calibration.py` holds it, the way
`SendspinSources` holds the line-ins:

- **The calibration track** is one more AudioSource of the provider, a chirp train
  generated by `calibration_chirp.py`. It plays through the regular playback path
  and is offered to no browse view or source list: only a session starts it.
- **A session** (`calibration_session.py`) takes the chosen speakers over, groups
  them onto a hidden Sendspin virtual player that the track is selected on as a
  live source, makes one speaker audible at a time, and puts every speaker back
  the way it was when it ends.
- **The `sendspin/calibration/` API commands** list the eligible speakers, start
  and stop a session, make one speaker audible, and turn the measured offsets into
  static delays.

The troubleshooter offers it as well: the out of sync problem a Sendspin player
declares hands over on the FINISH step `sendspin_sync`, with the `player_id` as its
result, while that player and at least one other speaker are eligible.

The delays of a run are relative to the earliest speaker of that run, so all
speakers that play together belong in one run.

The design, and the reasons behind it, are in [CALIBRATION.md](CALIBRATION.md).

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                      Music Assistant Server                          │
│                                                                       │
│  ┌─────────────────┐     ┌─────────────────┐     ┌───────────────┐  │
│  │ SendspinProvider│────▶│  SendspinServer │────▶│ Audio Streams │  │
│  │                 │     │   (port 8927)   │     │               │  │
│  └─────────────────┘     └────────┬────────┘     └───────────────┘  │
│                                   │                                  │
└───────────────────────────────────┼──────────────────────────────────┘
                                    │
                 ┌──────────────────┼──────────────────┐
                 │                  │                  │
                 ▼                  ▼                  ▼
          ┌───────────┐      ┌───────────┐      ┌───────────┐
          │  Browser  │      │ Mobile App│      │  Hardware │
          │(webserver)│      │(webserver)│      │(WebSocket)│
          └───────────┘      └───────────┘      └───────────┘
```

## Connection Methods

### 1. Direct WebSocket Connection (Local Network)

Hardware devices and local clients can connect directly to the Sendspin server:

```
ws://<ma-server-ip>:8927/sendspin
```

When 8927 is taken, the server uses the next free port and announces it over mDNS.

This is suitable for:
- Hardware players on the local network
- Native apps with direct network access
- Development and testing

### 2. Through the Music Assistant webserver (browsers and apps)

A client that only reaches the Music Assistant webserver, such as the web player in the frontend, connects through that webserver, which forwards the connection to the Sendspin server and passes the Sendspin protocol messages on unchanged in both directions.

| Route | Used when | Sign-in |
|-------|-----------|---------|
| `ws://<ma-server-ip>:8095/sendspin` | The client talks to the webserver directly | The first message is `{"type": "auth", "token": "<access token>"}`, answered with `{"type": "auth_ok"}` |
| The same route behind Home Assistant Ingress | Music Assistant is opened from Home Assistant | Home Assistant signs the request in, so the client sends no token |
| The `sendspin` data channel of a remote access session | The client connects over [remote access](../../controllers/webserver/README.md#remote-access-webrtc) | The user signed in on that session's API channel. A data channel opened before that sign-in is connected once it is done, and closed when it does not come within 10 seconds |

The player that connects over such a connection is made available to the API connections of the same browser or app: the ones signed in with the same access token, or the API channel of the same remote access session. Over Ingress, where the client sends no token, it tells which browser it is with `{"type": "auth", "ingress_client_key": "<key>"}` as its first message, the same key it passes on its API connection. [The webserver README](../../controllers/webserver/README.md#browser-and-app-players) describes how.

The webserver forwards the connection with the roles its user may use. The `controller` role, which carries the playback commands, is left out for a user who may not control players (such as a guest). Such a player still plays and shows what is playing.

## Implementing a Sendspin Client

### Web Browser (TypeScript/JavaScript)

A browser connects through the webserver and signs in with its first message:

```typescript
const socket = new WebSocket("ws://192.168.1.100:8095/sendspin");

socket.onopen = () => {
  socket.send(JSON.stringify({ type: "auth", token: accessToken }));
};

socket.onmessage = (event) => {
  // After {"type": "auth_ok"} the socket carries the Sendspin protocol
};
```

### Mobile Apps

Mobile apps have the same options: the direct connection or the webserver route on the local network, and the `sendspin` data channel of their remote access session when they are away from home.

### Hardware Devices

Hardware devices on the local network can connect directly via WebSocket:

```python
import websockets

async with websockets.connect("ws://192.168.1.100:8927/sendspin") as ws:
    # Sendspin protocol communication
    pass
```

## Player Features

Sendspin players support:

- **Volume control** - Set volume level (0-100) and mute. With "Allow older Sendspin devices and
  apps" off, a Sendspin client offers "Smooth volume transitions". A bridge offers it when the
  protocol it rides on does (see [Volume](#volume))
- **Synchronized playback** - Sample-accurate sync across grouped players
- **Per-player DSP** - Individual equalizer settings per device
- **5.1 and 7.1** - A client that lists such formats plays 5.1 and 7.1 sources in its layout, see [Players with a 5.1 or 7.1 layout](#players-with-a-51-or-71-layout)
- **Player grouping** - Create multi-room audio groups. A group plays at the sample rate of what it plays, kept within the lowest and highest rate its members play; a member at another rate gets the group audio converted to its own rate. A continuous stream keeps the rate of its first track; played track by track, a later track switches the rate only up, to a higher one
- **Metadata display** - Track info, artwork, progress
- **Playback control** - Play, pause, stop, next, previous
- **Repeat/Shuffle** - Queue control from clients, or control of the external source that plays, such as Spotify Connect. Clients are not offered the commands that source cannot do

## Sending ahead

A session sends its audio up to 30 seconds ahead of play time, which carries a remote
player through a stall of its network. A source that hands its audio over just-in-time
(`StreamDetails.is_realtime`: Spotify on its Soloist backend, YouTube Music) delivers only a
little faster than it plays, and on a queue that crossfades the streams controller holds the
end of such a track back for the fade out of what that source delivered beyond what the
session read of it. So on such a queue, for a track from such a source the session starts with
a send-ahead of 5 seconds for the first 5 minutes it streams that track, which then grows
evenly to the 30 seconds over the next 10 minutes. The source gets ahead of the session, and
the first track changes fade the way they do on a player that reads at play time. On a queue
that does not crossfade, the session sends 30 seconds ahead of every source.

A session that starts within 5 minutes of a DSP save of one of its players
(`DSP_LIVE_AFTER_SAVE_SECONDS`) sends less ahead, so that the next DSP change is heard soon:
2 seconds, or the longest minimum buffer or required lead of a member plus 1 second when that
is more (`_switching_buffer_limit_us`). It goes back to 30 seconds once no member had a save
for 5 minutes, and a session that started with the long buffer keeps it and restarts for a
DSP change. A loudness filter is the exception: when a volume change moves its bass boost, the
session hands the new boost over without a restart also with the long buffer, where it is heard
once the audio already sent has played, up to 30 seconds later.

The push stream schedules new audio at least the lead its players need ahead of now (the
longest required lead time or minimum buffer of a member, such as a bridge that starts its
device), and moves the play timeline of every player on when audio comes later than that. All
players then play a gap, in sync. So the send-ahead of a just-in-time source is always at
least 2 seconds more than that lead: the source may stall that long, as it does at the cold
start of its next track, without a gap. A move of the play timeline after the start of a
stream is logged as a warning, at most once a minute.

## Live sources with play times

A live source can tell when each part of its audio has to be heard (`LiveTiming` in
`helpers/live_timing.py`): the AirPlay Receiver passes on the times of the sending device. The
session then plays at those times, so its players are in step with the other speakers that
device plays to. A line-in gives the times its audio is due, for the same delay all the time.
`LiveTimeline` (`helpers/live_timeline.py`) decides where each chunk goes:

- **A source that hands its audio over late.** A line-in has its audio at its play time and not
  before (`LiveTiming.max_lead`), while the players need it ahead of that. All its audio then
  plays later by the lead the players need plus a margin (`_LIVE_SOURCE_MARGIN_US`), which
  covers a stall of the server of up to about 0.2 seconds.
- **Following the source.** The first audio is sent for its play time and the rest follows
  without a gap. A play time more than 20 ms off (a seek, a pause, a dropout) is a break: the
  players play a gap up to it, or the audio that repeats is skipped. Silence the server
  inserted while the source was quiet has no play time and is left out. When the source drops
  audio it delivered (a track skip), the players are cleared at once.
- **Clock drift.** The clocks of the source and the server do not run at exactly the same
  rate. `DriftResampler` makes up for that by resampling, by at most 0.05% (less than one cent
  of pitch) and steered slowly, so nothing is cut or repeated.
- **Delay and catching up.** A source that sends its audio with less lead than the players
  need gets it moved later by the push stream (see [Sending ahead](#sending-ahead)). The
  session keeps that delay, as skipping audio would only get it moved again. Once the lead has
  been 40 ms more than the players need for a second, the audio that is too late is skipped in
  one cut. That keeps a lead that varies, as that of audio that comes in blocks does, from
  causing a delay and a cut over and over. What
  the players need follows the group: when a player with a long minimum buffer leaves, the
  others catch up.
- **Announcements.** While one is mixed in, all audio plays in the order it came in, also
  across a track skip, so the clip is heard whole. After it the play times count again, with
  one gap or cut to get back to them.

## Announcements

While a session plays, an announcement is mixed into its audio: the music goes down, the
clip plays on top at the announcement volume and the music comes back. The stream is not
interrupted and a group stays in sync. A player that plays nothing has nothing to mix
into, so it offers no announcement of its own then and the players controller plays the
clip as a stream.

- **Where the mix happens.** `AnnouncementOverlay` sits at a fixed place in the session
  audio, before the DSP of the members, so one mix is in sync on every channel and gets
  the DSP of each player. Every chunk the session produces passes through it. The clip is
  wrapped in ducked silence (`helpers/announcements.py`, shared with AirPlay): a lead-in,
  the clip, a tail.
- **Audio that was sent already.** A session sends up to 30 seconds ahead. The commit loop
  cuts the stream at the first chunk the players can still take a replacement for (their
  lead time plus a margin), with a timed `stream/clear`, takes the chunks from the cut on
  out of its history and commits them again with the overlay mixed in. The member DSP
  processes start over and take the queued audio again, in order with what the producer
  feeds them. A filter that starts over without the audio before it clicks, so they first
  take the last second of audio before the cut, and what they make of that is dropped. A
  cut needs the audio of every channel as it was sent, so the stream keeps that for the
  channel of each player with DSP too, whatever the playback method: about as much as is
  sent ahead (30 seconds), as for the main channel. A live source (radio, line-in,
  Spotify Connect) has nothing sent ahead to replace: the clip starts with the audio that
  is sent next. A clip that runs past the last audio plays out over silence.
- **Audio that cannot be replaced.** A client that changes format with the next item only
  takes a cut from that item on, and audio in a format the session had before is not sent
  again, so the clip can only start with that item then. An announcement has to be heard
  soon: when the audio that was sent keeps it waiting for more than a few seconds, the
  session does not mix it in and the players controller plays the announcement.
- **Which session.** One mix is heard on every player of a session. So an announcement is
  mixed in for a player that plays alone, and for the members of a group player that
  announces: those calls name the group player, share the overlay of their session, and
  sessions that play for one group start at one planned instant. The same clip asked for
  on a member itself is an announcement of its own. A group gets the mix on all its
  members or on none: the first call finds out whether every session that plays for the
  group can take it, and when one cannot, every call hands the announcement back, so the
  group plays it itself and in step. A session that also plays for a player outside the
  group cannot: that player would hear it too. A call that comes later, also after the
  clip started or ended, only takes part in what its session has for the announcement. A
  player addressed alone while it plays with others is not mixed in.
- **Volume.** Each call sets the volume of its own player in the lead-in and puts it back
  in the tail. A client plays audio its output delay before its timestamp and changes its
  volume when the command arrives, so each command is sent that much earlier. The music
  under the clip is turned down further by what the volume change adds (the volume curve
  of the spec, amplitude = (volume / 100)^1.5), so it keeps the duck level; in a group the
  player that changes most decides, so the clip is clear on every player and the music is
  quieter than the duck level on the others. A player that was at volume 0 does not
  count there, unless they all were. Both only hold for the volume of the client
  itself: a volume that goes through another control (an amplifier, a Home Assistant
  entity) is set at the time of the audio, and the music is not turned down further for
  it. A player without a volume to set gets the clip at the level it plays at.
- **Bridged players.** A bridge takes the timed clear only when it can take back audio it
  handed its player: the AirPlay bridge does (see the Sendspin Bridge section of the AirPlay
  README), the squeezelite and Chromecast bridges do not. A group with an AirPlay speaker
  gets the mix on all its members; the cut is no closer than the bridge needs (its replace
  lead, how far ahead its speaker was sent audio already, next to its start lead). A
  session with a bridge that takes no timed clear offers no mix, and its players announce
  through the output they ride on. So does a bridged player that plays alone, when that
  output mixes announcements itself (AirPlay): it needs no cut, so the clip starts sooner.
- **The offer, and when it cannot be mixed in.** A player offers the announcement while
  its session plays, for a player that plays alone or whose group player announces, with
  the exceptions for bridged players above. The offer is part of the features of the
  player, which are read all the time, also by the session while it resolves the channel
  of a player. So it only looks at what is at hand, and whether the mix can start is
  checked when the announcement is asked for: the lead of the players, the audio that can
  be replaced and how long the announcement would wait. When it cannot, or the mix is lost
  before any of it was sent (the playback ended or changed its audio format while the clip
  was rendered, or the players refused the cut), the call raises
  `NativeAnnouncementUnavailable` and the players controller plays the announcement with
  its default implementation.
- **End.** The volume is put back and the call returns by the audio as it was sent: when
  the server clock passes the end of the clip and of the overlay in that audio, so a
  source that stalls moves both. A stop, a seek or new media ends the playback and the
  overlay with it; the volume is put back.

## Pausing

A pause fades the music out over one second before the group stream ends, when the
"Smooth transitions" setting is on (the default). `PauseFade` (`pause_fade.py`) takes the
place of an announcement overlay: the session cuts the audio sent ahead at the first chunk
the players can still take anew, as for an announcement, and commits it again faded out to
silence. The player shows the pause at once and the session publishes no position during the
fade, so the player keeps showing where it paused. The progress on the Sendspin devices stands
still there too, from the start of the fade. The pause returns once the fade played out:
about 3 seconds at most, and 5 when the source stalls. The queue holds the playback lock of the
player until then, so a play, a stop or another queue command waits for the fade and runs
after it. Adding the player to the group of another leader does not wait for that lock, and
neither does the switch button of a Sendspin device: when the player moves to another group
during the fade, the pause leaves that group playing.

The pause cuts the audio as a stop does when the setting is off on the player whose session
plays (for a group: its leader), when a player of the group takes no timed clear (a
squeezelite or Chromecast bridge, a client on a wire from before spec #177), when the fade
would start more than 2 seconds after the pause, once the last audio of the queue was sent
(up to about 30 seconds before it plays), while an announcement is mixed in, and for a live
source such as Spotify Connect or a line-in, which ends its audio itself when it pauses.

## Skipping

A skip to another item of the same queue (next, previous, a tap on a queue item, play now)
crossfades into that item when "Smooth transitions" is on and the player plays its queue track
by track, queued on the player: a playback method a Sendspin player offers once "Allow older
Sendspin devices and apps" is off. The session plays on and keeps its stream: it cuts its audio
at the first audio the players can take anew, as for an announcement, and from there the item
that played fades out over 0.3 seconds while the new item fades in (`SkipCrossfade`,
`skip_crossfade.py`). The two curves add up to the full level, so two loud items do not clip.
The item that played fades out with the audio the session had produced of it beyond the cut, so
its source is not opened again; when less of it is left there, before the end of the item, the
crossfade is shorter. The player shows the new item at once, and its position from where that
item starts. The session takes over the queue session the queue started for the item, so the
items after it are handed over as before. The queue opens that session before it loads the item,
which ends the stream the session reads; the session keeps the audio it has until the skip
arrives.

The new item plays at the cut when its first audio is there in time for the commit that places
it there. When it comes later, the item that played fades out to silence, and the new item
starts at the end of the crossfade. So does an item that ends or fails without audio.

A seek, a previous that restarts the item and media from another queue or source cut the audio.
A skip cuts it too when the setting is off, when the player plays its queue as one continuous
stream (the queue starts that stream anew for any item), when a player of the group takes no
timed clear, when the group has a bridged player, when the crossfade would start more than
2 seconds after the skip or the players take no cut in time, while an announcement, the fade of
a pause or another crossfade plays, once the last audio of the queue was sent (about 5 seconds
before it plays out), for an item pulled in a 5.1 or 7.1 layout, and for a live source.

## Volume

A volume command sets the volume of the client itself: the server sends the level and the client
applies it the moment it arrives (the spec asks for a short ramp against clicks). The audio sent
ahead never carries it. A client reports each level back, and that report is the level the player
shows.

With "Allow older Sendspin devices and apps" off, a Sendspin player declares `SMOOTH_VOLUME`, so
the players controller can glide a user's volume change on it as a series of levels (see
[Smooth Volume Transitions](../../controllers/players/README.md#smooth-volume-transitions)). A
bridged output passes each level on to the protocol it rides on, so it declares `SMOOTH_VOLUME`
when that protocol does, whatever that setting is, and glides while that protocol can
(`can_glide_volume`). A multi-channel player sends each level of a glide to all of its speakers. A
change made with a Sendspin controller (a Sendspin app, or the controls of a device) does not go
through the players controller, so it does not glide.

## Files

| File | Description |
|------|-------------|
| `provider.py` | Main provider class: the Sendspin server lifecycle, its clients and their pairing |
| `player.py` | Player implementation with playback, grouping, and metadata handling |
| `playback.py` | Playback pipeline with DSP channel processing and timed frame commits |
| `announce.py` | Announcements mixed into playback: which session, the volume around the clip |
| `announce_overlay.py` | The mix itself: the clip placed in the session audio, with the music ducked |
| `pause_fade.py` | The fade out of a pause, placed in the session audio like an announcement |
| `skip_crossfade.py` | The crossfade of a skip into another item, placed in the session audio like an announcement |
| `sources.py` | Line-in sources of source-role clients, with their clock bridge and autostart |
| `calibration.py` | Speaker calibration: the calibration track and the `sendspin/calibration/` API commands |
| `calibration_session.py` | A calibration session: grouping, isolating and restoring the speakers, and the offset to static delay maths |
| `calibration_chirp.py` | Generates the chirp signal of the calibration track |
| `multi_channel.py` | Multi-channel players combined from Sendspin speakers |
| `__init__.py` | Provider setup and configuration |
| `manifest.json` | Provider metadata |

## Dependencies

- `aiosendspin` - Async Sendspin protocol implementation
- `PIL/Pillow` - Image processing for artwork

## Players

Every Sendspin client is a protocol (`SendspinBasePlayer`) whose id is its client id, except a
speaker of a [multi-channel player](#multi-channel-players).

- A web or app player, a virtual player, a display, a visualizer, a light, a controller and an audio source exist only while they are connected (`session_only`): each is the native protocol of a player of its own, whose player id is its client id. Nothing is stored for one until its config is changed.
- Any other client is the native protocol of its player, unless that player has a protocol of its own from another provider: then it is an audio output of it. A client with a hardware MAC address that is seen for the first time joins the player of its device when there is one, as an audio output; it is the native protocol of a player of its own from its next connection on. A new client without one is the native protocol of a player of its own at once, as nothing else can tie it to a device.
- A client reports the MAC address it uses as client id or reports in its hello. A client whose id is not its MAC address also reports its id as an instance id, so several clients on one host stay separate players; a device whose client id changes from its MAC address to its key id keeps its player and settings.

## External Players (Protocol Bridges)

The Sendspin server supports external player registration for bridging other audio protocols. This enables cross-protocol grouping where Sendspin handles timing and synchronization.

### How External Players Work

External players are registered programmatically via `server_api.register_external_player()`:

1. The bridge provider creates a `ClientHelloPayload` with the device info and supported capabilities
2. The Sendspin server creates a `SendspinClient` and triggers `ClientAddedEvent`
3. The Sendspin provider creates a `SendspinPlayer` for this client, with the id of the bridged protocol as its underlying protocol
4. That Sendspin protocol is a derived audio protocol: it attaches to the player of the protocol it rides on, also while that protocol is away (through the player its record names), and is an available output only while that protocol is attached

A client whose record says it rides on another protocol is that bridge again when it connects before its bridge is set up, as the Sendspin Cast receiver app before sendspin-js 6 did after a restart: it is no browser player of its own then, although it reports as one.

The Sendspin Cast receiver app on sendspin-js 6 connects encrypted under its own key, which it creates on each launch, and cannot take the bridge client id. The Chromecast bridge asks the app for that key and its pairing token after each launch and when it finds the app running, and hands both to `bind_bridge_receiver`. It takes over an app it finds running only when the app reports the key stored for it, so an app another server launched is left alone until this server launches its own. The provider binds the key to the bridge client in aiosendspin (`bind_external_player_key`), so the app's connections are that client, and pairs the app with its token as soon as it connects (`BridgeReceiverAutoPairer`), so it plays with "Allow older Sendspin devices and apps" off. The pairing record stays under the key, which the provider stores with the output (`bridge_receiver_key`): a new key drops the record of the one before, also after a restart, and the record goes when the bridge is removed for good. The bridge reports the app ready only once its connection is paired.

The bridge managers (`SendspinBridgeManagerBase` in `bridge_manager.py`, subclassed by the AirPlay, squeezelite and Chromecast bridges) keep a bridge for the protocol that carries the Sendspin output of its player, for as long as that protocol is attached and the output is switched on. The interface they offer the bridged providers takes the protocol id of the bridged protocol.

A player whose device is a Sendspin client itself, such as an ESP32 with AirPlay and Sendspin, gets no bridge: that client is its Sendspin output. It keeps that place while it is away, until the user switches it off or it is removed; while it is connected as a browser or app, it is a player of its own and the bridge runs. A bridge that runs when the client joins the player stops; the stored record of the bridge output stays next to the record of the client, with its settings, for when the bridge is set up again.

A player has one Sendspin output, however many of its protocols can be bridged: one stored record with one switch and one set of settings. The record names its carrier, the protocol whose bridge registers the output, and keeps its client id for good. A bridge registers under the id of the record of its player; only a player without one gets a record, under an id of the device of the bridge that creates it. The player is what ties the bridges of one device together, because its protocols do not all report the same MAC address, or the same form of it.

A device has one output also while its protocols sit on two players: a bridge gets no output of its own while another player has the client id it would register under, in either form of the MAC address of the device, as a stored output or as the client of its bridge. It takes the id once that player lets go of it, such as when that player is removed for good. A player removed while none of its protocols is loaded (its device away since the start) wakes nobody: the other player takes the id at its next evaluation, such as when one of its protocols reconnects. Two players that each have an output of the device stored keep both; whichever bridge registers first has the device while it holds the client, and the other waits for it. Unlinking the protocol that carries the output from its player moves the record along, as every protocol riding on it moves.

Which protocol carries the output is decided in one place (`select_carrier`): the one that holds it with the best (lowest) `bridge_priority`, which each `SendspinBridgeManagerBase` subclass declares (squeezelite 10, AirPlay 20, Chromecast 30, 100 when a manager declares none). A protocol whose provider still loads comes first, as its priority is only known once its provider is loaded. A protocol the user has switched on holds the output when its manager says it qualifies while it is attached, and when it is the stored carrier while it is away or its provider still loads. So a speaker that is merely off keeps its place, while a protocol the user switched off, or whose provider is disabled, lets the next one take the output over. A protocol that never carried the output holds no place while it is away, because whether it qualifies is only known with its device there.

A hand-over never removes or creates the record. Under a lock per player, one step without a suspension lets the record follow its carrier (the carrier it names, the static delay of that carrier and what Chromecast asks for, below); then the bridge of the carrier before stops and the bridge of the new one registers under the same client id. The static delay is kept per carrier: the delay set for the carrier before is put aside in the record (`sendspin_bridge_static_delays`, by protocol id), and the one set while the new carrier had the output before comes back; without one, the default of the new bridge applies.

Sendspin over Chromecast is experimental. Chromecast leaves an output it carries switched off until the user switched it on once while Chromecast carried it (`sendspin_cast_opt_in`), and stores its warning with it (`protocol_experimental_note`). What it switched off is marked as its default (`protocol_off_by_default`), which tells that apart from an output its user switched off: AirPlay and squeezelite switch a default on when they take the output over, and leave an output its user switched off as it is. A save that switches an output drops the mark. An unchanged output switch submitted with a settings form leaves the carrier's default alone.

The bridges of a player are evaluated when one of its bridged protocols attaches or detaches, when its outputs change, when a provider loads or unloads, when its Sendspin output is switched and when a config of the player is saved.

### Implemented Bridges

| Provider | Bridge Location | Identifier |
|----------|-----------------|------------|
| AirPlay | `airplay/sendspin_bridge.py` | MAC address |
| Squeezelite | `squeezelite/sendspin_bridge.py` | MAC address |
| Chromecast | `chromecast/sendspin_bridge.py` | MAC address (Cast group: its uuid) |

### Implementing a New Bridge

To bridge another protocol to Sendspin:

1. Create a `ClientHelloPayload` with the device's capabilities
2. Call `register_external_player()` with an `on_stream_start` callback
3. Create a custom `Role` subclass to receive audio via `on_audio_chunk()`
4. Register the id of the protocol it rides on with `register_bridge_underlying_protocol()` before the client is registered
5. Set `follows_underlying_quality` on the role when the bridge sends its audio on in the playback quality of the protocol it rides on, as the AirPlay and squeezelite bridges do: the troubleshooter then offers the quality settings of that protocol

See the [AirPlay Sendspin Bridge](../airplay/sendspin_bridge.py) for a complete implementation example.

## Virtual Players

Other providers (typically plugins) can host a shared listening session on a
hidden, server-side "anchor" player via the public virtual player API:

```python
sendspin = mass.get_provider("sendspin")
player_id = await sendspin.create_virtual_player(
    owner_instance_id=self.instance_id,
    display_name="My Session",
)
...
await sendspin.remove_virtual_player(player_id)
```

A virtual player owns its own PlayerQueue and leads a native Sendspin group,
but never renders audio itself. Guest players (e.g. web players) are attached
and detached through standard grouping (`mass.players.cmd_set_members`) and
receive the audio stream, with join-catchup for late joiners. Because the
anchor is server-side and permanent for the session's lifetime, guests coming
and going never cause a group leader transfer.

Virtual players are hidden from the UI and not exposed to Home Assistant by
default, expose no volume controls (member volumes apply instead), and are
removed automatically when the owning provider unloads. Stale configurations
of virtual players whose owner no longer exists are swept on provider startup.

Virtual players are never auto-restored: when the Sendspin provider reloads
(or the server restarts), the owning provider must call `create_virtual_player`
again to restore its session anchor. A virtual player is a session-only player
with its client id as player id, so nothing is stored for it unless its config
is changed. A stored configuration (including the owner marker) is reused when
the same owner recreates the same player id; it is deleted on
`remove_virtual_player` or swept at startup once the owner provider no longer
exists.

## Players with a 5.1 or 7.1 layout

A client is streamed in 5.1 or 7.1 when its output channels setting asks for that layout and
it lists a format with six or eight channels: in a codec of the playback quality stored for
it when the client offers one, else in any codec (`SendspinPlayer.layout_channel_count()`).
Those formats are among its playable formats. The format of such a client is always set by
the server, and a format the client asks for itself has no say in its layout, so it never
replaces the layout its audio is made in.

A multi-channel player with a center, surround or rear speakers is a member with a layout
too, its speakers together: what follows holds for it, and
[Sets with a center, surround or rear speakers](#sets-with-a-center-surround-or-rear-speakers)
has what differs.

- **What a session pulls.** The stereo audio stays the audio of the session: its format, the
  main channel, the history and the announcements are the ones a group without a layout has.
  While a member has a layout, an item with more than two channels is pulled in the nearest
  of 5.1 and 7.1 it has (`pull_channel_count()`), and the stereo audio is the core's mix-down
  of each chunk. An item of one or two channels is pulled in stereo. A chunk carries both, so
  the two stay aligned through the queue, the history, a join and an announcement.
- **The level of the pulled audio.** With volume normalization an item plays at the gain of its
  stereo mix, whose fold turns every channel down: 7.66 dB for 5.1 and 9.89 dB for 7.1. Members
  with a layout do not fold it, so the session turns the pulled audio down by as much
  (`StreamsAudio.pulled_level_offset()`, asked with the first audio of each item) once the
  stereo audio is made of it, and every member of a group plays the item equally loud. The
  setting of the queue decides, not that of a member. An item whose gain does not follow from a
  loudness (normalization off, a fixed gain) keeps the level it is pulled at, and so does a
  live input. A chunk holds whether its pulled audio was turned down (`_PulledAudio`): a member
  that folds the audio into a layout with fewer channels gets it louder by the scale of that
  fold, so it ends at the same level. A continuous stream of 5.1 or 7.1 has the level of each
  item from the streams controller.
- **What a member plays.** A member with a layout has a pipeline of its own, as a member with
  DSP has, which always gives its layout. From a stereo item it takes the stereo audio and
  places it by its "Stereo upmix" setting (the front speakers by default), ahead of its own
  filters. Every choice plays the item about as loud as the front pair alone and keeps its
  bass on the front pair, so what the filters of the member make of the bass stays similar
  with every choice (see the streams controller's README). From a 5.1 or
  7.1 item it takes the pulled audio, converted by the core where the layouts differ: a 7.1
  item on a 5.1 member is the core's mix-down, with the item's side pair as the surround pair
  and its rear pair mixed into it, a 5.1 item on a 7.1 member plays its surround pair on the
  side pair and leaves the rear pair silent. A channel never changes its channel count, and
  no audio is left to aiosendspin to mix down, which does not scale it. A member without a
  layout plays the stereo audio as it does in a group without layouts.
- **Another layout in the next item** is a change of format, as another sample rate is: the
  queued audio is committed first, every pipeline starts over, and the history, a join that
  is catching up, the audio an announcement may replace and the warm-up of a filter stop at
  it. So a stereo item and a 5.1 or 7.1 item play gapless and do not crossfade: the streams
  controller mixes two items only when both are pulled in the same channel count.
- **A stream keeps the layout of each member until its next start.** The layout a member is
  streamed in is the one the server gave its client at the start of the stream or when it
  joined (`SendspinPlayer.streamed_layout`); the session pulls, converts and sends by it. A
  member that is sent audio keeps its pipeline, its channel and its format when a saved
  setting gives it another layout (another output channels setting, a playback quality that
  takes its layout away or brings it): its format is left as it is, and the new layout and
  format come with the start that follows, which the session asks for. A change that keeps
  the layout, such as another codec or sample rate, is set at once, as for a member without
  a layout.
- **A client that comes back while it is sent audio** may list other formats, and its role
  drops a format of the server that is no longer listed. Once the roles of the new connection
  are attached, before the client is sent audio again, the provider sets the format again
  of a client that is streamed in a layout or has one by now
  (`SendspinPlayer.on_reconnected()`); a stereo client plays what its role picks. A client
  that still lists the layout it is streamed in gets that layout, at a sample rate it lists
  now. One that does not is given the stereo audio of the session (the main channel) instead
  of its own channel, so its role never mixes down 5.1 or 7.1 audio, and the session is
  asked to start the stream again. The same holds while the last audio of a session plays
  out, when the pipelines are gone and the channel of the member still holds its audio.
  A client that comes back while it is sent no audio is left as it is. The start or the join
  that follows gives it the layout and the format it has by then: a member that joins is
  set to them before its pipeline is made, and the session reads its config again each time
  its channel is asked for until it has joined.
- **A live input** is one source, so it is pulled as an item of its channels is, also where a
  queue plays as a continuous stream: a 5.1 or 7.1 input in its layout while a member has
  one. It is opened once, and no member that joins starts it again.
- **A radio station** is a stream of its own on a continuous player too: the session asks the
  streams controller whether an item plays in the flow stream (`plays_as_flow()`), so a
  station is pulled as an item and a member that joins starts it again only as it would an
  item. No item is pulled in more channels than the streams controller buffers it in for the
  player (`SendspinPlayer.pull_channel_count(None)`), so a 5.1 or 7.1 station on a continuous
  player plays in the channels of its continuous stream: the layout its members share, or
  the stereo mix in a group of members with and without one.
- **An announcement** is mixed into the stereo audio and, on a 5.1 or 7.1 item, also into the
  pulled audio: the clip on the front pair, the music ducked on every channel. It is mixed in
  after the pulled audio was turned down, so the clip keeps its own level.
- **When a stream starts again.** A member with a layout that joins plays at once, whatever
  plays. A second after a join in a group with a layout, or after the layout of a member that
  plays changed, the session looks whether its stream has to start again
  (`SendspinPlaybackSession.check_restart_later()`), and starts it at the position it has,
  behind a command that runs. That is when a member is sent audio in another layout than it
  has by then, or when the item that is heard, or one opened behind it, was pulled in fewer
  channels than it would be now: a 5.1 item that plays as its stereo mix. A playback that
  was replaced meanwhile is left alone: the players controller starts a queue again itself
  for a saved output channels setting, and that start has the new layout. Nothing starts
  again when the last member with a layout leaves: the others play the stereo mix already,
  and the next item is pulled in stereo.

Limits that are accepted:

- A continuous stream (flow mode) is one stream, so it has a layout only when every member
  has the same one. A group of members with and without a layout plays it in stereo, and it
  starts again when a member that joins changes which of the two it is. In a continuous 5.1
  or 7.1 stream the core places the stereo items, by the "Stereo upmix" setting of the
  player that leads the group. In the stereo stream of a group with and without layouts a
  member with a layout places what it is given by its own "Stereo upmix" setting, as it
  cannot tell what was recorded: also the stereo mix of a 5.1 or 7.1 item, which All channel
  stereo then plays on every speaker of a side and Surround upmix spreads again.
- A pipeline in a layout takes no DSP change while it plays: a changed filter chain starts
  playback again. Loudness on such a member keeps the bass boost of the volume its pipeline
  started with, and follows the volume when the pipeline starts over: with the next stream,
  an item in another layout or at another sample rate, or an announcement.
- A member that joins hears what was sent ahead of an item pulled in another layout than the
  session pulls now as that audio converted by the core: a stereo stretch on its front pair
  whatever its "Stereo upmix" setting, a 5.1 or 7.1 stretch as its stereo mix.
- The level of a member with a layout steps at the end of a crossfade between two items that are
  turned down by a different amount, and loud peaks of an item that is turned up are limited more
  than on another protocol (see Volume Normalization in the streams controller's README).
- A member with a layout that joins once all audio of the last item of a queue was sent, in
  the seconds that are left of it, hears nothing until the next start: a join is finished
  with the next chunk the session sends. A member with DSP has the same.
- A member with a layout that joins a live input that was opened in stereo plays it in
  stereo, placed by its "Stereo upmix" setting, until the input starts again.
- A sync group that is not formed yet can open its first 5.1 or 7.1 item twice when the member
  that is to lead it still follows a player outside the group: the first time in the channel
  count of the group that member is still in.

## Multi-channel players

A multi-channel player combines Sendspin speakers into one player, each speaker on channels of
its own (`players/create_multi_channel_player`, offered through
`ProviderFeature.CREATE_MULTI_CHANNEL_PLAYER`). The layout of a set is every channel of its at
least two speakers, each once. The speaker on the LFE is its subwoofer and the speakers on
the other channels are its main speakers; in a set with a center, surround or rear speakers one
speaker can be both.
`LAYOUT_CHANNELS` in `multi_channel.py` is the one table of the layouts a set can have: making a
set, the choices of its settings, `players/multi_channel_layouts` and the reading of a group
that speakers report all follow from it. There are two kinds:

- **A stereo pair, 2.1 and 1.1** (a stereo pair or one speaker on front left and right with a
  subwoofer, and one speaker on the center channel with a subwoofer) play in the stereo stream
  of the session. A speaker plays one channel, or front left and front right when it takes
  two-channel audio (one of its formats has two channels); on front left and right it is
  streamed in a two-channel format, in the codec of its first one when the codec it is streamed
  in has none. A new set of one speaker on the center channel with a subwoofer plays front left
  and right on that speaker when it takes two-channel audio; a stored 1.1 set keeps its
  channels until the user changes them.
- **3.0, 3.1, 4.0, 4.1, 5.0, 5.1 and 7.1** (a set with a center, surround or rear speakers,
  `plays_in_layout()`) play in a 5.1 stream, or a 7.1 stream with rear speakers: the set has a
  layout as a client with a 5.1 or 7.1 output has
  (see [Players with a 5.1 or 7.1 layout](#players-with-a-51-or-71-layout)), and each speaker
  picks its own channels from that stream. A speaker can hold any of the channels of the set,
  one or more, and a speaker on more than one needs a client that takes audio of that many
  channels. `players/multi_channel_candidate_channel_counts` lists the counts of every speaker
  that can go up in a set, one channel always among them. See [Sets with a center, surround or rear speakers](#sets-with-a-center-surround-or-rear-speakers).

- The player is a silent server-side client, like a virtual player, with a stored protocol
  `sendspin_mc_<group id>`. Its record holds the group id (32 random bytes in base64url, as the
  Sendspin spec defines it) and per speaker its client id, name, channels and output delay
  (`speaker_<n>_*`). `speaker_<n>_channel` lists the channels in the order of the stream of the
  speaker; a single string reads as a list of that one channel. Combining removes the own
  Sendspin protocol of each speaker; a player that has no other protocol left goes with it.
- Only the player writes its record. Its group id and the client id, name and channels of each
  speaker have no config entries, so a config save keeps them as they are. Each speaker has
  these entries:
  - `speaker_<n>_state`: a label that says whether the speaker is online.
  - `speaker_<n>_display_name`: a label with the name of the speaker.
  - `speaker_<n>_channel_setting`: the channels the user sets, as one choice
    (`front_left||front_right` for left and right together), which the player takes into its
    record, swapping with the speaker that had them. The choices are the channels of each
    speaker it can swap with, and for the main speaker of a speaker with a subwoofer also center
    or left and right; more than one channel only for a speaker that takes audio of that many
    channels. A value that is no choice changes nothing, and neither do channels set in one
    save that make up no layout. The title of a choice comes from `strings.json` alone, which
    holds each channel, the pairs of a position (left and right, the surround pair, the rear
    pair) and center with the subwoofer, in the order of the layout. Any other list is sent
    without a title, for the client to name from the channels in its value.
  - `speaker_<n>_output_delay`: the output delay of the speaker, which also follows a delay the
    speaker reports itself.
- A set with a subwoofer has the settings of its crossover, above its speakers: whether the
  subwoofer has a crossover of its own, whether the main speakers are high-passed, the crossover
  frequency and the level of the subwoofer. Each is stored only once the user changes it, so a
  set without them plays with the defaults. A change starts the stream again.
- A speaker of a set is never a protocol. The provider knows the speakers of every stored set
  before its server starts and hands a speaker that connects to its set, so it does not matter
  whether the set or its speakers come first. The set takes its speakers into the Sendspin group
  it plays in, also when it joins another leader. Group members and leaders leave the speakers
  out: a group lists the set.
- The session of the leader gives each speaker a pipeline of its own: the DSP of the set, then
  the channel of the speaker, while it is in the group of the set. What follows in this point
  and the next is a set in the stereo stream. The subwoofer and a center
  speaker play the mono sum, and a speaker on front left and right the stereo signal as it is.
  The streams controller adds the crossover: the subwoofer is
  low-passed at the crossover frequency, unless it has a crossover of its own, and plays at its
  level; a main speaker is high-passed there while the subwoofer plays, unless the user lets the
  main speakers play the full range. Both filters are Linkwitz-Riley filters of 24 dB/octave,
  which sum flat; next to main speakers at full range the subwoofer gets one of 12 dB/octave,
  which adds the least bass around the crossover. The level of the subwoofer goes no higher than
  0 dB, as more clips loud bass. The signal path of the player is that of its main speakers:
  it reports the mono sum of a center speaker, and a player that splits the bass is never shown
  as bit perfect.
- While a main speaker is away the other main speakers play every channel, and while the
  subwoofer is away the main speakers play the full range. In a session that sends less ahead
  after a DSP save of the set (see [Sending ahead](#sending-ahead)) the speakers that play on
  switch to their new channels without a restart; in any other session such a change starts the
  stream again. A set is unavailable while none of its main speakers is connected, and the
  playback it leads stops then. The subwoofer is in the group only while a
  main speaker is, so it never plays on alone, also not for a player the set follows; it is
  back with the first main speaker. The silent client gets no pipeline and does not count for
  the sample rate of the session.
- A speaker is away while it is disconnected, and while it is out of the group of its set. One
  that is unavailable when the set takes its speakers joins once it reports available again. One
  that leaves by itself, as it is unavailable or went to a group of its own, comes back at the
  next playback session, or when it moves back into the group by itself; its switch finds that
  group also while the set is alone in it. The switch of a speaker in its set moves the whole
  set, and in the group of another player the set follows that player as a member.
- One volume: a level set on the set goes to every speaker, and a level a speaker reports itself
  goes to the others. A speaker that reports back a level the set sent changes nothing. A speaker
  reports its volume and mute together, so the one it repeats unchanged changes nothing either.
- A speaker can be added to a set (`players/add_multi_channel_speaker`) and removed from it
  (`players/remove_multi_channel_speaker`, by its number), as long as the speakers make up a
  layout: a subwoofer goes into a stereo pair and out again, but stays with a single speaker. Adding takes the speaker as combining
  does; removing lets it go as taking apart does, and the speakers after it move up a number with
  all their `speaker_<n>_*` values, so the numbers stay without a gap. A removal is also refused
  when a speaker that stays holds channels it can not play in the layout that is left: front
  left with center on one speaker has no place in a stereo stream, and a speaker on front left
  and right that is connected and lists no two-channel format can not play the music of a stereo
  stream alone. A speaker that is away tells nothing: it can come back with other formats.
- Both commands take an optional second speaker, for two speakers that only together leave a
  layout. The players controller refuses a call that names a speaker twice or one channel for
  both speakers, then hands the provider the channels of each speaker in one mapping for an
  addition (`add_multi_channel_speakers()`) and the numbers for a removal
  (`remove_multi_channel_speakers()`). What one speaker can play is the provider's to judge. The
  whole result is checked before anything is stored, so both speakers go in or out, or none
  does. A removal stores the group again on the speakers that stay.
- Taking a set apart is removing its player: its speakers register as clients of their own again,
  one that is away once it connects again. A speaker belongs to one set; a second request for it
  is refused.
- The set is also stored on each of its speakers that lets a server store its multichannel group
  (`set_multichannel_group` of the Sendspin spec), so another Sendspin server finds it too: the
  group id, the name of the set (at most 64 bytes) and the channels of that speaker, in the
  order of its stream. The surround pair of a set without rear speakers is stored under the
  names of the rear pair (`back_left`, `back_right`), as the Sendspin spec names the surround
  pair of 5.1, and under its own names (`side_left`, `side_right`) next to a rear pair
  (`stored_channel_names()`); the record of the set always holds the surround pair as the side
  pair. A speaker
  gets it when the set takes it, also when it connects again, and when it reports a group
  itself, each time only if it reports another group, other channels or none: the record of the
  set wins. A report agrees with the record when the group id and the channels in their order
  are the same (`report_agrees()`), where both names of the surround pair stand for it in a set
  without rear speakers. The name is no part of that, so a speaker that reports the
  group of its set under another name, or without one, gets nothing. A change made here (the
  channels, a speaker added or removed through the API, the name of the set) asks more of a
  report: only a speaker that reports exactly that group, name included, gets nothing; a
  speaker that joins from the group it reports is no such change. The set remembers which of
  its speakers could not be given such a change, as they were away or did not let a server
  store a group at that moment, and gives them the group with its name the next time it stores
  their group: when it takes them again or they report a group. That note is kept in memory
  only, so a restart in between leaves such a speaker the name it holds. Whether a speaker
  gets a group goes by what it reports only while nothing was sent to it over its connection,
  as it may not have answered a write yet. After a write (a group, or the removal of one as it
  left a set) it is sent a group whenever that is not the one it was sent last, and never that
  one again. So one that answers late gets no second copy, and one that reports another group
  after it got the group of its set (another server stored its own) gets it again only on its
  next connection, or after a change made here that changes its own group (the name of the
  set, its channels); two servers never store theirs in turn. A group counts as sent once the
  write went out. A speaker that has more than one channel in the set and whose client takes
  no audio of that many channels is given no group, as its role refuses one, and one that does
  not let a server store its group plays in its set all the same.
- A speaker that leaves its set, as the set is taken apart or it is removed from it, is let go
  of its group for good. The provider keeps each group a speaker was let go of
  (`multi_channel_released_speakers` in its stored values: by client id, each group id with its
  state; at most 8 per speaker, the oldest dropped first; read leaving out what is damaged). A
  group starts as to clear: the speaker gets it removed, whatever it reports at that moment, as
  it may not have answered the group it got yet, and again once per connection while it reports
  it, so one that is away
  at that moment, also over a restart, has it removed once it is connected. The first report
  after that of no group or another one moves the group to let go, and from then on the group
  is left alone on that speaker: when another server stores it on the speaker again, nothing is
  sent. A connected speaker that can not store a group and reports no group or another one is
  let go of at once. Adding the speaker to that same set by hand forgets the group again. The
  provider follows the groups every client reports from its first state on, also while it has
  no protocol, and once more after each connection, as a client that reports the group it
  reported before reports no change.
- Speakers that report a group the provider holds no set for, as another Sendspin server or the
  speakers themselves set it up, become the multi-channel player of that group by themselves, as
  combining makes it, with the group id, the name (else the names of the speakers) and the
  channels they report. That happens only when every connected speaker that reports the group
  reports channels it can play (as above), can go up in a set and was never let go of that group
  here (in either state), and their channels make up a layout. So a set taken apart here stays apart, also when
  another server that still holds it stores its group on the speakers again. A speaker whose
  partner is not connected stays a player of its own until it is, and speakers whose reports
  make up no layout stay as they are, with nothing stored on them. A group is read as a whole
  (`read_reported_set()`): the speakers its record holds, with the channels of the record
  whatever they report, and every other connected speaker that reports it. When all of them
  together make up a layout, those other speakers go up in the set on the same terms and in
  one edit, such as a subwoofer that connects later. The report of a speaker the set holds
  already starts that reading again, also after it connects, as what it reports can make the
  group whole for speakers that wait. The names `back_left` and `back_right` are read once for
  all reports of a group: as the rear pair when the reports also hold the side pair, or the
  record holds a rear speaker that does not report, else as the surround pair. So a 7.1 set
  whose surround speakers report later is first a 5.1 set, and its speakers get their rear
  channels in the same edit that takes the surround speakers. Reading a group stores nothing on a
  speaker: a set found
  without a name, or under a name that differs per speaker, keeps on each speaker what that
  speaker reports until the set is changed here. A
  group reported by speakers that do not let a server store it is combined all the same, and
  never written to them. When combining such a group fails, its speakers are players of their
  own again with their group untouched and nothing kept of them, and the group is not tried
  again before a restart.

### Sets with a center, surround or rear speakers

Such a set has a layout, as a client with a 5.1 or 7.1 output has: the set is the one owner of
it (`SendspinProvider.layout_owner()`), so its speakers count once, as the set, for what the
session pulls, for the layout of a continuous stream and for the restart
(`SendspinPlayer.layout_owners()`). The stream its speakers pick from is 5.1, or 7.1 when the
set has rear speakers (`layout_channel_count()`), whichever of those channels it has a speaker
for.

- **What a speaker plays** (`SpeakerOutput`, from `SendspinProvider.speaker_output()`). Its
  pipeline first brings what the session pulls into the layout of the set, by name
  (`get_ffmpeg_layout_filter()` of the core): a stereo item placed by the "Stereo upmix" setting
  of the set (the front speakers by default), a 5.1 or 7.1 item with each channel the set has
  no speaker for mixed into the ones it has, as the center of a 5.1 item on the front pair of a
  4.0 set. With volume normalization that fold leaves the item at the level of its stereo mix.
  Then the output plan of the set runs on that stream (see the streams controller's
  README): the bass rule of a set, the DSP of the set, the pick of the channels of this
  speaker and, for the subwoofer, a limiter last. A speaker on the LFE and another channel
  gets that plan twice, for its LFE and for its other channel, joined behind the limiter of
  its LFE. FFmpeg's own conversion is off for these pipelines and no audio is left to
  aiosendspin to mix down.
- **The channel count a speaker is sent.** A speaker on more than one channel is sent one
  channel each. A speaker on one channel is sent it in two equal channels when its client
  takes two-channel audio, else in the channel count of the first format its client lists. Its
  format is always set by the server, so a format the client asks for itself never replaces
  the count its audio is made in.
- **The subwoofer** is the speaker on the LFE, alone or next to other channels
  (`SetSpeaker.takes_bass`): with it the set has the settings of its crossover and the main
  speakers leave their bass to it. It is fed the same placed stream as the main speakers: the
  bass of every channel below the crossover and the LFE of the music, behind a limiter. While
  it is away nothing splits the bass and the main speakers play the full range.
- **A speaker on the LFE and another channel**, such as a stereo device on center and
  subwoofer, plays on its LFE what a subwoofer of its own is sent in one channel and on its
  other channel what a main speaker is, to the sample and with the DSP of the set on as well.
  The bass the crossover moves to the subwoofer, the level of the subwoofer and its limiter
  never turn its other channel down. For a limiter of the DSP the LFE of the music counts as
  it does for every main speaker. A subwoofer of its own is usually sent two channels, and
  then plays louder once its limiter works: 2.0 dB with a 20 Hz tone at full scale on every
  channel (see the streams controller's README). It counts as a main speaker for who is
  there to play, so it stays in the group while the others are away, and as the subwoofer for
  the bass: the stream starts again when it leaves or returns.
- **A main speaker that is away is not mixed into the others.** Every speaker keeps its own
  channels, the stream plays on without a gap, and what the missing speaker plays is not
  heard until it is back; its state line says so. It joins the stream that runs when it
  returns, on the timeline of the others.
- **A continuous stream** of a queue is built in the layout of the set by the streams
  controller (`get_stream(flow_layout=)`) when every member of the group plays in that one
  layout and at least one of them is a set (`_item_pull()`): the session hands the layout and
  the "Stereo upmix" setting of the player that leads with the read, and the speakers pick from
  it without a conversion of their own. Such a stream does not tell its stereo items, so the
  subwoofer is fed as for music in 5.1. Every other read is without a layout, and the
  speakers bring it into theirs: an item of a player that plays item by item, a station, a
  live input, the stereo stream of a group with a stereo player or with a player of another
  layout, and the stream of a group that renders one stream for all its members.
- **Sets of different layouts in one group** share a continuous stream in stereo, which each
  places on its own speakers. The layouts are compared, not the width of their streams
  (`pull_channel_count()`): a 3.0 and a 5.1 set both pick from a 5.1 stream, but one that is
  built in the layout of the 5.1 set would be folded once more for the 3.0 set, at another
  level. Item by item, each item is pulled in the channels of its source and every set brings
  it into its own layout.
- **A stream keeps the set-up it started with** (`StreamSetup`): the layout, the channels and
  the channel count of each speaker, whether the subwoofer plays, the crossover settings and
  the "Stereo upmix" setting. A change of any of them while the set is sent audio (a speaker
  added or removed, channels swapped, a saved setting, the subwoofer that leaves or returns)
  leaves the pipelines and formats of that stream as they are and asks the session for one
  restart (`stream_outdated()`, read by `SendspinPlaybackSession.check_restart_later()`); the
  start takes the set-up the set has by then. A speaker that is added meanwhile is in the
  group from that start on. A main speaker without the LFE that leaves or returns is no
  change of the set-up.
- **A client that lists other formats when it comes back.** One that no longer takes audio in
  the channel count its speaker is streamed in leaves the group at once and is never sent the
  whole mix; its state line names the count. It is back when its client lists the count
  again, or when the stream starts in a count it takes. The formats are read each time the
  client connects, also for a speaker that stays out of the group until the next start, as
  one whose connection came back at once does.

Limits that are accepted:

- The pipeline of every speaker runs the whole DSP of the set ahead of its pick, so a filter
  of the set runs once per speaker, and twice for a speaker on the LFE and another channel.
- An announcement is part of what the session pulls, so the pipeline of a speaker brings it
  into the layout of the set together with the music it is mixed into.
- The limits of a member with a layout hold for a set, see
  [Players with a 5.1 or 7.1 layout](#players-with-a-51-or-71-layout).

## Related Documentation

- [Sendspin Protocol Specification](https://github.com/Sendspin/spec)
- [Speaker calibration](CALIBRATION.md)
- [Music Assistant Remote Access](../../controllers/webserver/README.md)
