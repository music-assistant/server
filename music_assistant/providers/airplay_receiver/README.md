# AirPlay Receiver Provider

The AirPlay Receiver shows Music Assistant players as AirPlay speakers, so an iPhone, a Mac or an
Apple TV can play to them. What arrives becomes a live source (`AudioSource`) on the player.
[shairport-sync](https://github.com/mikebrady/shairport-sync) does the AirPlay side: this
provider runs it, feeds its audio to the player and turns what the AirPlay client does into
player commands.

## Module layout

```
airplay_receiver/
├── provider.py      AirPlayReceiverProvider: the receivers, their sessions and the live source
├── block_audio.py   Reads the audio of shairport-sync with the time each block has to be heard
├── metadata.py      Reads the metadata of shairport-sync: play state, volume, titles, artwork
├── helpers.py       Finds shairport-sync and reads what that build can do
├── setup_flow.py    Asks for the players
└── bin/             Configuration template for shairport-sync, and how to get the binary
```

## One receiver per connected player

The provider has a single instance. Every player picked in its settings gets a receiver of its own:
a shairport-sync process with its own port, configuration file, audio pipe and metadata pipe. These
follow from the player id as it was stored when the player was picked, so they stay the same after a
restart, a rename of the player or a merge of it into another one. When two picked players are
merged into one, a single receiver stays.

- **Start and stop.** Players become available after the plugin has loaded, so receivers start and
  stop on player events, one reconcile at a time. A receiver stays up while its player is
  temporarily gone and stops when the player is removed.
- **Restart.** shairport-sync reads its configuration only when it starts. A new player name or lip
  sync correction restarts that one receiver and disconnects its client.
- **Failure.** A shairport-sync that exits is started again, five times at most. After that only
  that receiver is given up, until its player comes back or the provider reloads. One that exits
  without any output can't run on this machine at all, so that unloads the provider with an error.
- **Announcing.** shairport-sync announces nothing itself. It hands its mDNS services to the
  metadata pipe and Music Assistant publishes them, with the address the server is reached on and a
  host name of its own. The AirPlay provider recognizes that host name, so Music Assistant does not
  find its own receivers as speakers.

## AirPlay 1 and AirPlay 2

Receivers are classic AirPlay (AirPlay 1) until the "Receive AirPlay 2" setting is on. With
AirPlay 2 the Apple device can pick several of them at once, also together with other AirPlay 2
speakers.

AirPlay 2 gives every part of the audio a time on a shared PTP clock. PTP uses UDP ports 319 and
320, which only one process per host can have, and the AirPlay provider needs them too to play to
AirPlay 2 speakers. So all of them share one daemon: `PtpDaemon` of the AirPlay provider
([ptp_daemon.py](../airplay/ptp_daemon.py)) also takes the place of `nqptp`, the clock service
shairport-sync normally needs. It runs while either provider holds it, and gives each receiver the
clock of its client through shared memory with a name of its own.

- **The daemon must not restart during a session.** shairport-sync tells it which client's clock to
  follow only when a session starts, so a new daemon would leave the receivers without a clock and
  silent. The server corrects its timeline for the drift of the host's clock
  (`helpers/timeline_clock.py`), and the daemon has to restart for that. So a correction waits until
  no AirPlay 2 client has a session. A client that is paused still has one.
- **AirPlay 1 is the fallback.** When something is missing (see [bin](bin/README.md#airplay-2)), the
  log says what and the receivers run as classic AirPlay.

Several receivers that play together know nothing of each other. The Apple device has a session with
each, with play times on the same clock, and each player plays its own audio at those times.

## Audio

```
shairport-sync → audio pipe → BlockAudioReader ─┬─ get_audio_stream(): the audio ──→ player
                                                └─ LiveTiming: its play times ─────→
```

- **Play times.** Blocks of audio carry the time they have to be heard, on the raw clock of the
  host. A block without one fills a gap and follows on, or is silence before the first audio, which
  is dropped. Players that follow the play times of a live source (AirPlay and Sendspin) play in
  step with the client's other speakers and its picture. Any other player plays the audio as it
  arrives. See [Live Sources](../../controllers/streams/README.md#live-sources).
- **Each stream has a `LiveTiming` of its own**, also when it has the stream details of the one
  before. The silence the server adds while a client sends nothing is counted in it, or all audio
  after that would play at the wrong time.
- **Lead.** shairport-sync hands audio over 1.5 seconds before its play time, or less with a large
  lip sync correction. A player that follows the play times gets it right away. For any other player
  the receiver holds it until 1 second before its play time. That way a lip sync correction shifts
  the sound by its full length on both.
- **Format.** The audio keeps the rate and depth the client sends: 44.1 kHz 16-bit for classic
  AirPlay and AirPlay 2 realtime audio, up to 48 kHz 24-bit for AirPlay 2 buffered audio. A stream
  keeps the format it opened with, so playback starts again when the client switches to another one.
- **The pipe is always read**, also when no player plays the source, as shairport-sync would block
  on a full pipe. A stream gets what arrives from the moment it opens.
- **A flush** (a skip, a seek or a pause) drops the audio that waits for the stream and starts a new
  epoch in its `LiveTiming`. A player that follows the play times then drops what it still holds.

## From the client to the player

The client is in charge. AirPlay gives a receiver no way to start it, so the source can only be
selected while a client streams, and has no play, pause or skip of its own. The metadata pipe tells
what the client does:

| Item | The client | Music Assistant |
|------|------------|-----------------|
| `pbeg`, `pend` | starts or ends its session | does not restart the PTP daemon in between |
| `abeg` | starts to stream | makes the source selectable and plays it on the connected player |
| `pfls` | pauses, seeks or skips | pauses the player if no `prsm` follows within 2 seconds |
| `prsm` | plays on | plays on the player that was paused |
| `aend` | is gone, or paused (AirPlay 2), for 10 seconds | stops the player; the source can no longer be selected |

A `pfls` right after a `prsm` belongs to that same start and is ignored: they come from different
threads of shairport-sync, so they can arrive in the wrong order.

- **Another player can take over.** The source is exclusive: selecting it on another player stops it
  on the first one, and the client notices nothing. Every stream claims the source with an id of its
  own, so the late end of an old stream never releases it for the new one.
- **A player that cannot play yet** (its device is off) gets the source once it can. The client only
  tells once that it starts, so the receiver has to wait for the player itself.
- **Volume.** The volume of the client goes to the player that plays the source. The first one after
  a start is skipped, as the client sends it by itself and it would change the volume of the player.
- **Titles and artwork** show on the player while it plays the source. The artwork is served from
  memory, under a path with a hash of the image.
