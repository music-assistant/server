# Room Correction Controller

Room correction corrects how a player's speakers sound in their room. A correction is stored as a named profile of that player, and the player plays its active profile as the first stage of its DSP, ahead of the user's own filters.

## Profiles

A profile holds:

| Field | Content |
|---|---|
| `profile_id` | 16 hex characters. |
| `name`, `player_id`, `created_at` | The name, the player the profile belongs to and when it was saved. |
| `session_id` | The measurement the profile was saved from. |
| `test_volume` | The player volume the test signals played at. |
| `variant` | The version of the correction: `parametric`, `detailed`, `bass_timing` or `full_timing`. |
| `sound` | The sound setting it was designed with: `preset`, `bass_db` and `treble_db`. |
| `options` | The design options it was designed with, each name with whether it is on. |
| `level_match_db` | The gain the profile plays with. |
| `peq` | For a parametric profile, its `bands` (channel, type, frequency, q, gain), `preamp_db` and `channel_gain_db` per speaker, null for other versions. |
| `correction` | The sample rate, channel count and delay in samples of the taps in `correction.wav`. |
| `format_version` | The profile file format. |

The taps hold the whole correction, also that of the bands in `peq`. They have 1 channel for one speaker, 2 channels (one per speaker) for a stereo pair, or 4 channels for true stereo (L, R, R, L).

**Downloading a profile.** `GET /room_correction/profiles/<profile id>/correction.wav` returns a profile's taps, `GET /room_correction/profiles/<profile id>/equalizer_apo.txt` the bands of a parametric profile without true stereo taps as an Equalizer APO configuration (its preamp without `level_match_db`, then the bands of every speaker, then a `Channel: L` and `Channel: R` block with that speaker's cut and bands). Both need a bearer token or a Home Assistant Ingress login (401 without) of a user with the `config.players.read` scope and access to the profile's player (403 without), and answer 404 for an unknown profile or a file it does not have.

The commands:

- `room_correction/profiles/list` returns a player's profiles as `RoomCorrectionProfile` models, newest first. They leave out `player_id`, `test_volume`, `level_match_db`, `peq`, `correction` and `format_version`.
- `room_correction/profiles/rename` renames a profile, also in the playback details of the streams that play it.
- `room_correction/profiles/delete` deletes a profile. When its player played it, the player's room correction is switched off. Files that cannot be deleted are logged as an error, and the profile may then be back after a restart.
- `room_correction/get(player_id)` returns the player's setting as a `RoomCorrectionSetting` model (`player_id`, `enabled`, `profile_id`). A setting whose profile is not stored counts as off.
- `room_correction/set(player_id, enabled, profile_id)` switches room correction on or off and chooses which profile plays. Switching off keeps the chosen profile.

Every change of the setting sends `room_correction_setting_updated` with the setting. Every change to a player's profiles sends `room_correction_profiles_updated` with the player's profiles. Errors carry their `RoomCorrectionErrorCode` in the error data as `code`. A command with an invalid value, such as a rename to a blank name, fails without one.

Each command also needs the user's access to the player it is about, as the player commands do: the player named in the command and the player that holds its profiles, or the player of the profile. A user limited to other players gets `InsufficientPermissions`, and the two events only reach users with access to the player.

A profile belongs to the player whose DSP config the player streams with. For a group of one player without DSP of its own, that is the player. When a player is merged into another one, its profiles move along. Its setting moves too when the other player has chosen no profile, and then plays there. When a player is removed, its profiles are deleted.

## The room correction stage

Room correction is a setting of its own next to the player's DSP config, stored under `room_correction/<player id>/setting`. It plays whether the DSP is on or off, DSP presets never hold it and applying one leaves it as it is. The player's own filters follow it while the DSP is on. The stream's DSP details report room correction in `room_correction_name`, never in `filters`, and report the state `enabled` while it plays with the DSP off. Room correction does not play while grouping keeps the player from DSP (the stream's DSP details then say `disabled_by_unsupported_group`) or when its profile is not stored.

**Limiter.** A correction never raises a frequency above 0 dB, but it changes the shape of the waveform, so audio at full scale can peak above full scale behind it. Measured on hard limited noise and a 50 Hz square wave, that is up to +1.5 dBFS for a version that corrects the level only, +2.8 dBFS with the bass timing corrected and +4.4 dBFS with the timing of the whole range corrected. While the player's DSP is off, a limiter follows the correction as the last stage, with the settings of a Safety Limiter filter at its defaults, and the stream's DSP details list it as a Safety Limiter in `filters`. While the DSP is on, nothing is added: the chain after the correction is the user's own, with or without a Safety Limiter. The limiter of volume normalization sits ahead of the correction and keeps its own rule. It plays while the DSP is off, so a stream then has both, and with the DSP on normalization leaves the limiting to the user's chain.

A change of what the room correction plays (`room_correction/set`, deleting the profile that plays) reaches playback as a DSP save does: the streams of the player hand over to it or restart once, the clients get `player_dsp_config_updated` with the unchanged DSP config and then `player_dsp_applied` once the change is heard, and the streams that start in the next 5 minutes get the live DSP stage (see the streams controller's README). Every `room_correction/set` lets those streams get the stage, also one that changes nothing that plays. That one sends `player_dsp_config_updated` and `player_dsp_applied` at once, unless an earlier change still waits for its `player_dsp_applied`: it then sends nothing, and that event answers both.

The stage runs first, ahead of the DSP filters. On a stream at another rate than the taps it first resamples to the taps' rate. Then `apad` adds as much silence at the end as the taps' delay, `afir=irnorm=-1` convolves with the taps as they are (a 4-channel profile with `pan` to L, R, R, L before it and back to stereo after it), `atrim` with `asetpts` drops the delay from the start, the level match gain follows, and the stream returns to its own rate. An impulse therefore comes out at its own sample and the stream keeps its exact length, except that a stream at another rate than the taps can end one or two frames later. A profile with more than one channel is skipped on a stream that does not have two channels. The stream's DSP details carry the profile's name.

## Stored data

Everything lives under `room_correction/` in the Music Assistant storage folder.

| Path | Content |
|---|---|
| `profiles/<profile id>/profile.json` | A profile, as listed above. |
| `profiles/<profile id>/correction.wav` | The profile's taps at their own rate, as 32 bit float. |
| `profiles/<profile id>/room.json` | What the profile can be designed again from. |

The setting lives in the Music Assistant config under `room_correction/<player id>/setting`, removed with the player. The profiles are read once when the server starts. An entry is skipped with a warning that names the reason when its `profile.json` is unusable or of a newer `format_version`, or when its `correction.wav` is missing, unreadable, of another format than `profile.json` names, longer than 20 s, silent or holds values that are no numbers. Any other error while reading an entry skips it the same way, and a profiles folder the server cannot list leaves it without profiles.

## Measurement sessions

A session measures one player with a microphone, usually the one in a phone. A client (the Music Assistant frontend or the companion app) starts it, follows it through its events and sends its commands, and a capture client streams the microphone to the server. A command that changes something needs the `config.players.write` scope, one that only reads the `config.players.read` scope. Each command also needs the user's access to the session's player and to the player that holds its DSP, as the player commands do, and is refused with `InsufficientPermissions` without it. Ending a session only needs access to the session's player, so a user can end their own session also after the player was grouped under a leader they may not use.

### Starting a session

`room_correction/session/start` returns the session as a `RoomCorrectionSession` model. `session/get` returns it too, `session/list` returns a list of them and `session/cancel` returns nothing. Every `room_correction_session_updated` event carries it, with the session id as its object id. The start sends the first one. A user who is limited to some players gets the events of the sessions of those players only. The start takes:

- `player_id`: a session measures one player that plays alone. A group player, a player that is grouped or synced with others and a player whose streams take the DSP settings of another player fail with `grouped_player`: ungroup the player first. A multi-channel player, such as a stereo pair that is one player, is measured as one player.
- `mode`: `seat` or `room`.
- `replace`: a player that has a session refuses the start with `session_exists` and the session's `session_id` in the error data. With `replace` the start ends that session instead, which reports `replaced`.

### Clients that drive a session

Any number of clients may send the commands of one session, and each follows it through its events.
An error of a command carries its `RoomCorrectionErrorCode` in the error data as `code`. `room_correction/session/get` returns a session. `room_correction/session/list` returns the sessions that have not ended, optionally only those of one `player_id`, so a client can find a session another client started. It leaves out the sessions of players the user may not use. `room_correction/session/cancel` ends a session.

The deep link `musicassistant://app/room-correction?session_id=<id>` opens the full wizard in the companion app, joined to that session, and `musicassistant://app/room-correction?player_id=<id>` opens the start of a measurement for that player when no session runs yet.

A session that gets no command for `IDLE_CLOSE_SECONDS` is closed and ends with `idle_closed`. `session/get` and `session/list` do not count.

### Session states

| State | Meaning |
|---|---|
| `waiting_for_mic` | No capture client is connected. |
| `ready` | Connected and waiting for the next command, nothing measured yet. |
| `failed`, `cancelled` | The session ended. Its `error` says why. |

### Capture clients

A capture client holds an authenticated WebSocket on `/room_correction/capture` of the Music Assistant webserver and streams mono audio for as long as the session runs. The server keeps the last `CAPTURE_RING_SECONDS` of it in a ring buffer and maps its own clock to sample positions, so the client never decides when a recording starts. A session has one capture client: a new one takes over and the earlier one is closed. No more than `CAPTURE_MAX_CLIENTS` capture at a time on the server, a client beyond that is refused. When the client of a waiting session disconnects, the session goes back to `waiting_for_mic`. A client that disconnects gives up the audio it sent at once, so only connected clients hold any.

- **Platforms:** `android` and `ios` (the companion app) and `desktop` (the desktop app). Any other platform is refused.
- **Handshake:** an `auth` message with a token (left out for Home Assistant Ingress connections), then `hello` with the session id, the sample rate (`MIN_CAPTURE_SAMPLE_RATE` to `MAX_CAPTURE_SAMPLE_RATE`), `channels: 1`, the format (`f32le`, `s16le` or `s24le`, all little endian, `s24le` with each sample packed in 3 bytes), the platform and the device model, of which `CAPTURE_MODEL_MAX_CHARS` characters are kept. A session that has ended is refused with `unknown_session`. The server answers `ready`. The user needs the `config.players.write` scope and access to the session's player and to the player that holds its DSP. A refused client is closed with code 4001 and the reason.
- **Timing:** the server maps its clock to samples by the earliest arrival of recent frames (those of the last `CAPTURE_ANCHOR_WINDOW_SECONDS`, `CAPTURE_ANCHORS_MAX` at most), since network delay only makes frames late. A client that sends `"timestamps": true` prefixes every frame with its capture time. The server then fills a gap of `CAPTURE_GAP_MIN_SECONDS` or more with silence (a buffer the capture pipeline dropped).
- **Audio:** the server sends `level` messages to the client `LEVEL_MESSAGES_PER_SECOND` times a second and updates the session's level meter (`capture.level_dbfs`) every `LEVEL_METER_INTERVAL_SECONDS`. The client also gets every session update as a `session` message, and `done` once the session is cancelled. After that the server closes the connection and lets go of the audio it held.


## Code map

`music_assistant/controllers/room_correction/`:

- `controller.py`: the `RoomCorrectionController` core controller: API commands, routes and what it stores.
- `profiles.py`: the profile store, kept in memory so a stream never waits on the disk.
- `session.py`: the session class, made of the layers below.
- `session_base.py`: what every session is: its player, its state, its capture client and its events.
- `capture.py`: the capture WebSocket, the ring buffer and the clock mapping.
- `constants.py`: file names, limits, states and error codes.
