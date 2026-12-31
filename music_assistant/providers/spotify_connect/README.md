# Spotify Connect Provider

The Spotify Connect provider makes any Music Assistant player (or sync group) appear as a
device in the official Spotify app via Spotify's Connect protocol. Selecting that device in
the Spotify app streams audio into Music Assistant; the player's transport and volume
controls are proxied back to Spotify. Music Assistant needs **no** Spotify Web API
credentials and **no** configured Spotify *music* provider for this.

The provider supports two interchangeable playback engines ("backends"), each in its own
subdirectory with its own README covering the internals:

- **[`soloist/`](soloist/README.md)** — wraps **Spotify Soloist**, Spotify's official
  headless Linux client (recommended).
- **[`go_librespot/`](go_librespot/README.md)** — wraps
  **[go-librespot](https://github.com/devgianlu/go-librespot)**, a community-built,
  reverse-engineered client.

## Module layout

```
spotify_connect/
├── provider.py      SpotifyConnectProvider: everything MA-facing (backend-agnostic)
├── base.py          SpotifyConnectBackend: the abstract backend contract
├── models.py        Normalized models shared across the boundary (BackendEvent, ...)
├── setup_flow.py    Multi-step setup: engine choice, Soloist terms/API key, players
├── helpers.py       Small shared utilities (device id, go-librespot binary lookup)
├── soloist/         Official Spotify Soloist engine (backend + runtime + README)
└── go_librespot/    Community go-librespot engine (backend + client + README)
```

## The provider / backend split

**`SpotifyConnectProvider`** (`provider.py`) owns everything Music Assistant sees: one
Connect device (a backend daemon plus its AudioSource item) per connected player, the
StreamDetails, the queue claim, the play_media debounce, take-back-playback, volume-sync
policy and live StreamMetadata. It never talks Spotify: it drives a
**`SpotifyConnectBackend`** (`base.py`) per daemon and consumes the normalized
`BackendEvent`s from `models.py`, so it does not know (or care) which engine is running.

A backend owns everything specific to one way of talking to Spotify: daemon lifecycle and
supervision, credentials, the wire protocol, and audio delivery. It reports state changes
as `BackendEvent`s through a single async callback and answers `get_stream_source()` /
`get_audio_reader()` for the audio path.

### Shared provider behaviors (backend-independent)

- **AudioSource item**: one live item listed under this provider when browsing, played through
  the standard `play_media` flow (`exclusive`, `allow_external_trigger`, `can_initiate`).
  Starting it from MA resumes the last known Spotify context on this device.
- **Externally triggered playback**: a `PLAYING` or `BUFFERING` event of the active session
  fires a debounced `play_media` on the target player (an explicitly selected player, else
  the daemon's own connected player). When that player is not available (and no power
  control wakes it), the Spotify session is released instead, so the app does not show
  playback on a silent speaker.
- **Pause → paused player**: a `PAUSED` event silences the active player at once and leaves
  it paused on the source, also when Spotify is still `BUFFERING`. A player that was idle and
  has not started yet is only stopped; the source stays selected on it. A stream that the
  player requests only after the pause (a Cast loads it first) stays silent and claims nothing,
  so the next `PLAYING` event starts a new one.
- **Taking playback back**: when the session is on another device (moved away in the
  Spotify app, or on the Connect device of another player) and the user presses play or
  selects this source in MA, the last seen context is played on this device — the
  backend's `play()` contract includes claiming active device status. Whether the track
  continues at its position is up to the backend (Soloist does, at the position Spotify holds
  for the session).
- **Stream teardown → release**: stopping the MA player or clearing the queue releases
  the Spotify session (`deactivate`), so the Spotify app drops the device as its
  playback target instead of staying tethered to it.
- **Announcements**: before a clip replaces the music, the provider pauses Spotify and drops
  the old stream's claim. Ending that stream leaves the Connect device selected. A transfer
  or a new play from the Spotify app takes precedence over automatic resume.
- **Session inactive → bounded stop**: when the user deselects the device in the Spotify
  app, the active MA player is stopped (bounded, so a slow player cannot wedge it).
- **Live metadata**: title/artist/album/artwork/position are pushed into the active queue
  item's `StreamDetails.stream_metadata` — the same channel ICY radio metadata uses.
- **Seek re-sync**: a seek in the Spotify app (a reported position more than 2 s from
  where the live metadata's position says playback is) asks the player to follow Spotify to
  the new position (`resync_live_source()`). AirPlay supports it (for a sync group, its
  leader re-syncs): it reports the new position at once and plays out the short stretch of
  audio it still has queued. Other players ignore it. A seek made while paused needs none
  (the resume plays a new stream from Spotify's position), and a start is never re-synced,
  so a track plays from its start. A position reported right after one reported while
  buffering is no seek: Soloist reports a new track at 0 while buffering, and with crossfade
  on it then plays seconds in. Nor is a position the backend marks as a correction: Soloist
  announces a seek with a `playback_changed`, and corrects a track a Spotify Mix transition
  started seconds in with a bare `position_sync`.
- **Volume dedupe/grace**: Spotify-side volume events are de-duplicated and ignored briefly
  after a session becomes active, so the player's own volume wins on (re)connect.

## Engine comparison

|  | Spotify Soloist | go-librespot |
|---|---|---|
| Origin | Official Spotify client | Reverse-engineered community client |
| Setup | Personal API key (created once, needs Premium) | None |
| Accounts | Free (with ads) or Premium | Premium-family accounts that used this engine in the past year |
| Max quality | Lossless up to 24-bit/44.1 kHz (Premium; actual quality opaque) | Ogg Vorbis 320 kbps |
| Audio delivery | PulseAudio pipe-sink → FIFO (`NAMED_PIPE`) | Daemon stdout pipe (`CUSTOM` stream) |
| Pause behavior | Pipe delivers silence → provider has the player paused | Stream ends cleanly (EOF) → provider has the player paused |
| Queue control | Session-side queue verbs (add-to-queue, shuffle, repeat) + queue/options events | Transport only |
| Volume | Two modes: pin at 100% (default) or sync with compensation | `external_volume`: MA owns volume |
| Risk profile | Binary downloaded from Spotify's CDN, 90-day build expiry | Phased out by Spotify, which can refuse it at any time |

The setup flow defaults new setups to Soloist. Its first step asks for the Soloist
download consent and presents both engines as expanded choices, as an advanced setting for
a new setup and a setup on Soloist: go-librespot is only offered openly to a setup that is
on it or to a system Soloist cannot run on. Existing
pre-backend-split configs migrate to go-librespot. Loudness normalization,
crossfade and streaming quality are provider settings, applied by the engines themselves
(see the per-engine READMEs for the mechanics). Streaming quality is a ceiling, not a
guarantee: Spotify still downshifts on a slow connection and falls back when a track or the
account has no file at that tier, and what it actually delivered is not observable — so the
reported source format is the tier that was asked for, the same ceiling the Spotify apps
show.

## One device per connected player

The provider runs as a single instance driven by the connected-players multi-select in its
options (also asked as the last setup step when the plugin is added): every selected player
gets its own daemon with its own credentials/cache directory (keyed by
`{instance_id}_{safe_player_id}`), its own zeroconf advertisement and
its own AudioSource (`item_id` = player id). The advertised device name follows the
connected player's name through a template setting, so a rename restarts that daemon with
the new name. A connected player usually becomes available only after the plugin loaded, once its device is
found: daemons start (and stop) from the players' availability and removal events through a
lock-serialized reconcile. All daemons share the Soloist
managed binary install and API key.

## Related documentation

- **AudioSource contract:** `AudioSourceMixin` in `music_assistant/models/media_capabilities.py`
- **AudioSource MediaItem:** `music_assistant_models.media_items.AudioSource`

---

*Update this document when the provider's design changes materially.*
