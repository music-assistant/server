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

Profiles live under `room_correction/` in the Music Assistant storage folder:

| Path | Content |
|---|---|
| `profiles/<profile id>/profile.json` | A profile, as listed above. |
| `profiles/<profile id>/correction.wav` | The profile's taps at their own rate, as 32 bit float. |
| `profiles/<profile id>/room.json` | What the profile can be designed again from. |

The test signal a measurement session plays lies in the folder of that session, `room_correction/sessions/<session id>/` in the cache folder, while it plays. The folder is removed when the session ends, and the server clears all of these folders when it starts.

The setting lives in the Music Assistant config under `room_correction/<player id>/setting`, removed with the player. The profiles are read once when the server starts. An entry is skipped with a warning that names the reason when its `profile.json` is unusable or of a newer `format_version`, or when its `correction.wav` is missing, unreadable, of another format than `profile.json` names, longer than 20 s, silent or holds values that are no numbers. Any other error while reading an entry skips it the same way, and a profiles folder the server cannot list leaves it without profiles.

## Measurement sessions

A session measures one player with a microphone, usually the one in a phone. A client (the Music Assistant frontend or the companion app) starts it, follows it through its events and sends its commands, and a capture client streams the microphone to the server. A command that changes something needs the `config.players.write` scope, one that only reads the `config.players.read` scope. Each command also needs the user's access to the session's player and to the player that holds its DSP, as the player commands do, and is refused with `InsufficientPermissions` without it. Ending a session only needs access to the session's player, so a user can end their own session also after the player was grouped under a leader they may not use.

### Starting a session

`room_correction/session/start` returns the session as a `RoomCorrectionSession` model. Every other `session/` command returns it too, except that `session/list` returns a list of them and `session/cancel` returns nothing. Every `room_correction_session_updated` event carries it, with the session id as its object id. The start sends the first one. A user who is limited to some players gets the events of the sessions of those players only. The start takes:

- `player_id`: a session measures one player that plays alone. A group player, a player that is grouped or synced with others and a player whose streams take the DSP settings of another player fail with `grouped_player`: ungroup the player first. A multi-channel player, such as a stereo pair that is one player, is measured as one player.
- `mode`: `seat` or `room`.
- `replace`: a player that has a session refuses the start with `session_exists` and the session's `session_id` in the error data. With `replace` the start ends that session instead, which reports `replaced`.
- `volume`: the volume the test signals play at. It starts at `QUIET_START_VOLUME`, so the first signal never plays loud, and a volume given at the start is capped at `TEST_VOLUME_CAP`. `session/set_volume` can raise it to any volume. A player without volume control fails with `no_volume_control`.
- `mono`: measure the player as one speaker even when its output is stereo, see [Measuring](#measuring). Off by default.

### Clients that drive a session

Any number of clients may send the commands of one session, and each follows it through its events.
A command that does not fit the session's state is refused with `invalid_state`.
An error of a command carries its `RoomCorrectionErrorCode` in the error data as `code`. `room_correction/session/get` returns a session. `room_correction/session/list` returns the sessions that have not ended, optionally only those of one `player_id`, so a client can find a session another client started. It leaves out the sessions of players the user may not use. `room_correction/session/cancel` ends a session.

The deep link `musicassistant://app/room-correction?session_id=<id>` opens the full wizard in the companion app, joined to that session, and `musicassistant://app/room-correction?player_id=<id>` opens the start of a measurement for that player when no session runs yet.

A session that gets no command for `IDLE_CLOSE_SECONDS` is closed and ends with `idle_closed`. `session/get` and `session/list` do not count.

### Session states

| State | Meaning |
|---|---|
| `waiting_for_mic` | No capture client is connected. |
| `ready` | Connected and waiting for the next command, nothing measured yet. |
| `level` | The live level step plays pink noise while the user sets the test volume. |
| `phone_check` | The quiet check and the level step run. |
| `measuring` | A test signal plays at the current spot. |
| `spot_done` | A spot is done (recorded, refused or skipped), waiting for the next command. |
| `failed`, `cancelled` | The session ended. Its `error` says why. |

### Capture clients

A capture client holds an authenticated WebSocket on `/room_correction/capture` of the Music Assistant webserver and streams mono audio for as long as the session runs. The server keeps the last `CAPTURE_RING_SECONDS` of it in a ring buffer and maps its own clock to sample positions, so the client never decides when a recording starts. A session has one capture client: a new one takes over and the earlier one is closed. No more than `CAPTURE_MAX_CLIENTS` capture at a time on the server, a client beyond that is refused. When the client of a waiting session disconnects, the session goes back to `waiting_for_mic`. A client that disconnects gives up the audio it sent at once, so only connected clients hold any.

- **Platforms:** `android` and `ios` (the companion app) and `desktop` (the desktop app). Any other platform is refused.
- **Handshake:** an `auth` message with a token (left out for Home Assistant Ingress connections), then `hello` with the session id, the sample rate (`MIN_CAPTURE_SAMPLE_RATE` to `MAX_CAPTURE_SAMPLE_RATE`), `channels: 1`, the format (`f32le`, `s16le` or `s24le`, all little endian, `s24le` with each sample packed in 3 bytes), the platform and the device model, of which `CAPTURE_MODEL_MAX_CHARS` characters are kept. A session that has ended is refused with `unknown_session`. The server answers `ready`. The user needs the `config.players.write` scope and access to the session's player and to the player that holds its DSP. A refused client is closed with code 4001 and the reason.
- **Timing:** the server maps its clock to samples by the earliest arrival of recent frames (those of the last `CAPTURE_ANCHOR_WINDOW_SECONDS`, `CAPTURE_ANCHORS_MAX` at most), since network delay only makes frames late. A client that sends `"timestamps": true` prefixes every frame with its capture time. The server then fills a gap of `CAPTURE_GAP_MIN_SECONDS` or more with silence (a buffer the capture pipeline dropped).
- **Audio:** the server sends `level` messages to the client `LEVEL_MESSAGES_PER_SECOND` times a second and updates the session's level meter (`capture.level_dbfs`) every `LEVEL_METER_INTERVAL_SECONDS`. The client also gets every session update as a `session` message, and `done` once the session is cancelled. After that the server closes the connection and lets go of the audio it held.

## Measuring

The server plays test signals on the player, cuts their recordings out of the capture client's audio and analyzes them. A session walks through a fixed order of steps, one command per step. The measurement engine (`music_assistant/helpers/room_correction/`) is plain numpy and scipy code with no Music Assistant state. Its calls block for up to a few seconds, so the session runs every one of them in a worker thread, and the controller loads the engine only when the first session needs it. Only one analysis runs at a time on the whole server, whatever the session, the checks of the phone check included, and a spot takes about `REFERENCE_SPOT_ANALYSIS_SECONDS`. An analysis that is cancelled keeps its turn until its thread is done, since nothing stops a thread.

The session measures every channel the player plays: `FL` and `FR` when the output channels of the protocol that renders its audio are stereo and the session was started without `mono`, otherwise one channel, `ALL`. A 1.1 multi-channel player (a center speaker with a subwoofer) is one channel too, since both of its channels play from the same speakers. `mono` is for a speaker that plays a stereo stream from one driver. It is a choice of the measurement, not of the player, so each measurement makes it again.

`session/cancel` on a session that measures stops what it plays and gives the player back as it was. An idle close does the same, but leaves the music off. While the session's player is grouped or synced with others, `measure` and `level/start` are refused with `grouped_player`, since a test signal would take the player out of its group. A step checks that again right before it stops the player and right before it plays, and a test signal that plays when the player joins a group ends its step. Either way the step ends with `grouped_player` and the group keeps its player.

### Modes and spots

The mode decides where the user holds the microphone and how the spots are weighed. The session tells how many spots it recommends (`spots_recommended`, from `SPOTS_RECOMMENDED`) and how many it takes at most (`spots_max`, from `SPOTS_MAX`). In `seat` mode the spots stay within arm's reach of the seat (`seat`, `left`, `right`, `forward`, `back`) and the seat counts double. In `room` mode they are the `seat` and then other places where people listen, chosen by the user (`room_other`), all weighed alike.

The first spot (index 0) is the seat. The session sends a `spot_hint` for the spot to measure next (`next_spot`), and the UI turns it into text. The recommended count is only shown to the user, nothing in the session enforces it.

**Progress.** While something runs that takes time, the session holds `progress` with the `stage` (`measuring` or `analyzing`), the `fraction` done, the estimated `seconds_left` and `step_seconds_left`, and the session is sent every `PROGRESS_UPDATE_SECONDS`. `measuring` covers the phone check and the recording of a spot. For a spot, `seconds_left` lasts until its analysis is done, after the analyses of earlier spots that still run or wait, and `step_seconds_left` until its recording ends, which is when the user may move. `analyzing` is a spot's analysis between spots. The estimates scale `REFERENCE_SPOT_ANALYSIS_SECONDS` by how long the last spot analysis took on this server. Before the server analyzed a spot, `seconds_left` is null except in the phone check.

**Time left of the measurement.** Once the phone check passed, the session's `measurement_seconds_left` estimates how long measuring the recommended spots still takes: what is left of the recording that runs, then for every recommended spot still to measure (a kept spot measured again among them) `MOVE_SECONDS` to move there plus its signal, then the last spot's analysis or the analyses still running, whichever ends later. It is 0 once the recommended spots are measured.

**Flags.** The session tells clients which commands fit the step it is in, so a client shows the buttons without working it out itself:

| Flag | True when |
|---|---|
| `phone_checked` | The phone check passed or the user continued past it, and the volume has not changed since. |
| `can_measure` | A capture client is connected and the session is idle or in the live level step. |
| `can_set_volume` | No spot is kept yet and the session waits for a microphone, is idle or in the live level step. |
| `can_start_level` | No spot is kept yet, a capture client is connected and the session is idle. |
| `can_skip` | The phone check passed and the session is idle. |
| `can_continue_anyway` | The phone check or the current spot was refused and the session is idle. |

### Steps and what the user does

1. **Connect a microphone.** The user opens a capture client for the session. The session moves from `waiting_for_mic` to `ready`. When the client disconnects during an idle state, the session goes back to `waiting_for_mic`.
2. **Live level step (optional).** `room_correction/session/level/start` plays pink noise on all speakers for up to `LIVE_LEVEL_SECONDS`. Every `LIVE_LEVEL_UPDATE_SECONDS` the server judges the last `LIVE_LEVEL_WINDOW_SECONDS` of recording against a sample of the room of `LIVE_LEVEL_FLOOR_SECONDS` taken before the noise, and reports it in `live_level` with its `snr_db` and a `hint`: `too_loud`, `not_heard`, `too_quiet` or `good` (`live_level_check` in `checks.py` holds the limits). Until the speaker is first heard, no hint is reported for as long as a recording runs past its signal (see [Start delay](#what-happens-on-the-player-during-a-step)), as the player may still be starting. The user changes the test volume with `room_correction/session/set_volume` while it plays. The noise stops when its time is up (`timed_out`), on `level/stop`, or when the user sends `measure`, which then runs the phone check.
3. **Phone check.** The first `room_correction/session/measure` runs it. Once the player reports it stopped what it played, the phone records `QUIET_CHECK_SECONDS` of silence (the quiet check). While it records, the session shows `checks.quiet_live` with, once an earlier check measured the sweep level, a mark below it (`limit_dbfs`) that the noise should stay under. Then the player plays the level step: a timing marker, then the same stretch of pink noise at the levels of `LEVEL_STEPS_DB`. From this the server checks that the recording follows the played levels (the gain control self-test), measures the signal to noise ratio (SNR) per octave, sets the sweep level and picks the pilot tone frequencies. The session reports `checks.quiet`, `checks.level` with a `hint` of `too_loud` or `too_quiet` when another test volume would measure better (none after a `recording_hiccup`, which tells nothing about the volume), and `checks.self_test`. When an issue asks for a repeat, the user can change the volume and measure again, or go on with `continue_anyway`.
4. **Spots.** Each further `measure` plays the test signal at the current spot. While it plays, the session reports which sweep plays (`sweep`). Once the recording ends, the spot is `analyzing` and the session moves on to `spot_done`, so the user can measure the next spot while the server analyzes this one. Analyses run one at a time in recording order, each against the spots kept before it. After its analysis the spot is either kept (`ok`) or marked `repeat`, with the spot's issues in `issues`. A `repeat` spot comes first: `next_spot` points at the lowest one once nothing records, with its issues in the session's `issues` until the next step or change clears them, and the user measures it again, skips it with `skip_spot` (status `dropped`) or keeps going with `continue_anyway` (status `failed`). Only the seat plays an extra quieter sweep per speaker, the level check. `room_correction/session/measure_again(index)` makes a kept spot the one to measure next while no spot waits for a repeat, for example after a `phone_unsteady` note. Its next measurement replaces it.

After the last spot (`spots_max`) nothing is left to measure: `can_measure` and `can_skip` are false, and `measure` and `skip_spot` are refused with `invalid_state`. `session/cancel` then ends the session and gives the player back.

The test volume can change until the first spot is recorded and not refused. Changing the volume clears the phone check, so it runs again. Nothing changes the volume between spots.

### What happens on the player during a step

Every step that plays a signal stops the player and waits until it reports stopped, for `PLAYER_STOP_TIMEOUT_SECONDS` at most, switches its DSP and its room correction off in memory (`set_dsp_bypass`, nothing is stored), and plays a file with `SIGNAL_LEAD_IN_SECONDS` of silence in front of the signal (`LIVE_LEVEL_LEAD_IN_SECONDS` for the live level step, which samples the room in it). So the loudness filter, every other DSP filter and a profile that plays never color a test signal. After each step, also when it fails or is cancelled, the player gets its DSP and room correction back and is stopped. Its queue would take the test signal for its own item, so from right before the signal until the player reports that it stopped the queue follows no report of the player (`changing_hands` of the queue controller). It follows its player again earlier when it starts playback itself, when someone else or a group takes the player, and when the session ends. A queue that was paused or stopped, or that played and is not resumed, so keeps its item and position. Only a player that takes longer than `PLAYER_STOP_TIMEOUT_SECONDS` to stop the music itself, and reports it once the signal plays, can move the position ahead by that time.

The first step takes the player over: the session keeps what the player played and stops it. Before a signal plays, in this order, a player that is switched off is switched on (without its auto play on power on), a muted one is unmuted and the test volume is set, each only where needed. The session keeps what it changes just before it sends the command, so a player that is still starting up when the session is cancelled is switched off again. The test volume stays for every later step.

From the takeover until it gives the player back, the session watches the player. Playback the session did not start is someone else's: other media than the test signal, the earlier music named again after the player had named the signal, or anything that plays between two steps. After a stop, a player may report once more that it plays what it played before, so that counts only once it lasts (`RESUMED_CHECK_SECONDS`). The step that runs then ends with `playback_failed` and stops nothing anymore. The session never stops such playback and puts nothing back on that player, not the volume, the mute, the power or the music, and its next step takes the player over anew. Such playback that starts during a step may start without the DSP and room correction, so the session hands both to it as it lets go of the player (`follow_dsp_change`), which restarts it once on a player that restarts for a DSP change, unless the player has neither of them on. The session goes by what the player reports, so a player that never names the test signal as its media cannot show that its earlier music was started again while a signal plays.

Once measuring ends, the server waits until the player reports it stopped playing, for `PLAYER_STOP_TIMEOUT_SECONDS` at most, and then puts back what the session changed: the volume when it set one, the mute and the power. A player that is grouped by then stays on, as switching it off would take it out of its group. When the switch on was cancelled or failed, the session waits up to `PLAYER_POWER_ON_TIMEOUT_SECONDS` for the player to report it on, as one that still reads off takes no switch off, and a player that came on but is not reachable is switched off at its power control. When the player's queue was playing at the takeover, its item resumes at the position it was at (a radio station from its live stream), and another source that played is asked to resume as `players/cmd/resume` does. That is best effort: a source whose plugin ended its own session when the player stopped, as Spotify Connect does, has nothing left to resume. Nothing resumes when the session closes as idle or the server stops, or on a player that is grouped by then.

**Start delay.** A player needs time between asking for a signal and playing it: to buffer, to wake an amplifier, to line up with a group clock. The recording starts when the signal is first asked for on the stream server, or once it is encoded for a player that needs to know its length, less `SIGNAL_HEAD_MARGIN_SECONDS`, or when the play command returned if nothing asked for it within `SIGNAL_FETCH_WAIT_SECONDS`. Until a recording heard a timing marker, it runs `SIGNAL_TAIL_SECONDS` past the end of its signal, which is as late as the analysis looks for the marker (`MAX_LATENCY_S` in `checks.py`): a start delay of up to 10.5 s, which is that search less the margin and the lead-in, is measured, and a longer one reports `speaker_not_heard`. From then on the session keeps the start delay of every phone check and spot that heard its marker (how much later than scheduled the marker arrived, less the margin and the lead-in), also of a recording that ended before its signal did. The next recording runs past its signal by the longest delay seen, plus the difference between the longest and the shortest, plus `SIGNAL_TAIL_AFTER_DELAY_SECONDS`. So a recording that was cut short gets a longer one when it is measured again. The sweep the session shows and the volume change of the level check follow the latest delay.

The signal is served from the stream server under `/room_correction/<protocol id>/<token>.<codec>`, which players reach without credentials. The id is that of the protocol that plays the signal, as in the URL of a queue stream: MusicCast tells by it that the server plays on it. The token is random, and the URL is withdrawn after the step, or earlier as [Supported players](#supported-players) tells. The media handed to the player is a flow stream that names the signal's length. The file has a sample rate and bit depth the player takes: the rate the signal is rendered at (`ANALYSIS_SAMPLE_RATE`) and 24 bit where the protocol that renders its audio supports them in the codec it is sent, else its highest supported rate below that, and 16 bit where it takes no more. A signal at another rate is resampled as a stream would be. The player gets it in the codec of the playback quality setting of that protocol when that is `flac`, `wav`, `mp3` or `aac`, else in the first of these the protocol plays, else in `flac`. So AirPlay, which plays only ALAC, and a Snapcast or Sendspin player set to Opus or PCM get `flac`, which their provider decodes itself as it takes PCM from the server. A player that fetches its audio over HTTP and plays none of the four cannot be measured. The signal is encoded with the settings of a queue stream, and sent as the file itself for `wav`. A player that needs to know the length of what it plays (`requires_content_length`) is sent it once all of it is encoded, with its length, as for announcements. MP3 and AAC carry no bit depth. They change the measured responses and the corrections by 0.02 dB or less, and their encoder delay of about 22 ms is part of the start delay the timing marker finds. Some players ask for the URL under another extension (Sonos for example under `.aac`), so only the token part of the path is matched, and the signal is sent in the codec the extension names, or in the one picked above for an extension that names none of these. The signal is no queue stream: a player that fetches its audio over HTTP reads the file or its encoding as it is, and a provider that takes PCM from the server gets it decoded without any pacing. So a measurement does not depend on how the server paces a stream, and the recording window above covers whatever the player buffers before it starts.

### What is measured and how

#### Test signals

Every capture platform gets **exponential sine sweeps**: a tone that glides from 10 Hz to 20 kHz, faster at high frequencies. A sweep with the default rate lasts about 3.8 seconds. Each speaker plays 3 sweeps, interleaved across speakers, each one 0.4 seconds after a **timing marker** (a 0.2 second chirp from 1 to 8 kHz). An end marker per speaker closes the schedule. When the level step found the room noisy in the bass, the sweeps play twice as slowly (about 7.6 seconds), which raises their SNR. The seat's schedule adds one sweep per speaker after 3 seconds of silence, the **level check**. The sweep itself is at full level: 1 second into the silence the session lowers the player's volume by 10 steps (not below 1) and waits up to 1.5 seconds for the player to report it, so the whole chain plays quieter, like music at a lower volume. The next step sets the test volume again. The analysis compares only the response shape of the two levels, and leaves the comparison out when the phone moved before the quieter sweep. Until the phone check measured the player's start delay, the session cannot time the change and the level check plays at the test volume, which finds no level dependence.

Two **pilot tones** play on the first output channel at 15 dB below the sweep level. Pilot A sits near 5 kHz and hops down to near 150 Hz when the sweep reaches 1 kHz. Pilot B sits near 8 kHz and hops to near 250 Hz at 1.6 kHz. Each frequency is picked within 4 % of these values where the level step showed the strongest response. The pilots let the analysis follow the phone's input gain while the sweep plays.

The sweep peak level starts at -6 dBFS. The level step lowers it, never raises it, and by at most 20 dB: down to where the worst octave from 125 Hz to 4 kHz keeps 30 dB SNR, and further when the recorded sweep peak would come closer than 1 dB to full scale.

#### From recording to responses

`analyze_spot` in `analysis.py` turns one recording into a response per speaker. A recording that holds samples that are no numbers, or that ends before its schedule does, measures nothing and is refused with `recording_hiccup`.

1. **Dropped audio.** A capture that skips a buffer shifts every later marker. Up to 4 such drops of 2 ms or more are found from the marker timing, placed by the phase of the pilot tones, and filled with silence (`recording_repaired`).
2. **Clock.** The markers are found by matched filtering, searched up to 12 seconds into the recording. A least squares fit gives one arrival offset per speaker and one clock rate, so drift between the player's and the phone's clock (up to 300 ppm) is resampled away. When the rate changes once mid-run, a second rate takes over from that moment.
3. **Gain tracking.** The pilot tones are removed from the recording. The low ones are taken out as the first speaker plays them into the room, measured once without them, so the room's own decay around them stays and the ringing they start goes. They are judged up to the silence before the level check, since the volume changes in it. When they show that the phone's gain moved with the sweeps by more than 2 dB beyond noise, and the other gates pass, the gain is undone (`gain_control_compensated`).
4. **Impulse responses.** Each sweep is deconvolved into an **impulse response** (IR), the sound the room returns for one short click. Each repeat is aligned on its own direct sound within 5 ms of the first, then the repeats are averaged: as complex spectra when their timing is steady, as power when it is not. Repeats that a short noise hit (a knock, a cough) are left out at the frequencies the sweep played during that noise.
5. **Windowing.** The spectrum of each IR is taken with a window that depends on frequency: it rises over 2 ms before the direct sound and falls over 15 periods after it, between 3 and 500 ms long, so the bass is judged over a long window and the treble over a short one. The grid has 481 frequencies from 20 Hz to 20 kHz, about 1/48 octave, thinned to 1/12 octave for the UI.
6. **Per channel.** The analysis stores a 0.5 second IR with the direct sound at 10 ms (and a 1 second one for the bass mode decay), the response in dB, an SNR per frequency from the spread between repeats, and the arrival time and level (500 Hz to 4 kHz) relative to the first speaker.

**Rate steering.** Some speakers keep in sync by steering their own playback rate, which moves the markers by hundreds of µs. When the pilots show such a rate (`speaker_rate_unsteady`) or the markers miss the clock fit (`recording_hiccup`), the recording is analyzed a second time with the steering undone (`time_warped`). The pilots' phase, followed every 25 ms, gives the playback delay over time, fitted so that the rate stays flat between jumps. The recording is resampled onto the schedule's clock by that delay, and the steps above run on the result. The markers are left out of the fit, so they still check the timing. When the rate check fired, the pilot gate keeps its first reading, since the pilots' levels still follow the steering.

A spot's timing is precise enough for the timing versions (its **phase is usable**) when two checks pass: every timing marker lands within 50 µs of the fitted clock, so the recording did not stretch or skip, and the three repeats of each speaker start within 0.1 ms of each other (about 3.4 cm of sound travel), so the phone did not move. Spots that fail still count for the versions that correct the level only. Only spots that pass are used to design the timing versions.

### What it detects

Every finding is an issue (`RoomCorrectionIssue`) with a code and a severity, and where it applies the speaker (`channel`), the earlier spot it matches (`spot`), the `cause` and the frequency ranges it concerns (`ranges_hz`). The UI maps the code to text. A `repeat` or `refuse` issue marks the step for a repeat (the session treats both the same). `info` issues are shown but do not stop anything.

| Code | Where | Severity | When it fires |
|---|---|---|---|
| `sudden_sound` | Quiet check | info | One short sound during the silence: the 50 ms frames over 20 dB above the median form one run of at most 0.5 seconds, like a knock, a beep or a tap. The noise levels the check reports leave it out. |
| `too_noisy` | Quiet check | info | 50 ms frames of the silence are over 20 dB above the median, in more than one run or for longer than 0.5 seconds, so someone talked or something made noise. |
| `speaker_not_heard` | Level step, spot | refuse | A speaker's timing markers stand less than 20 dB over the noise in the matched filter. |
| `clipping` | Level step, spot | repeat | The recording reaches 0.99 of full scale during a noise step or a sweep. |
| `level_dependent` | Level step, seat | info | An octave band changes by over 2 dB more or less than the whole signal between noise steps, or the quieter sweep gives a response shape that differs by over 2 dB. Something in the chain shapes the sound by level, so the response is only right at the test level. |
| `recording_repaired` | Spot | info | Dropped capture audio was put back as silence. |
| `recording_hiccup` | Quiet check, level step, spot | repeat | The recording holds samples that are no numbers, is too short to judge or ends before its signal does, or after the clock fit a marker still lands over 2 ms off. |
| `gain_control_uncorrectable` | Spot | refuse | The pilots show a gain control that cannot be undone: the two pilots disagree by 0.8 dB or more in step with the sweeps, drift by 0.3 dB or more at their hops, or fade by 1 dB or more in the silence before the sweeps (a noise suppressor learning them as noise) while their levels do not move apart during the sweeps, or fade again at the next attempt of a spot that faded. |
| `phone_unsteady` | Spot | info | The pilots move apart in a way that does not repeat with the sweeps (over 0.5 dB), as a moving phone causes, while the gain span is over 2 dB and the spot's phase is not usable. Not reported when `speaker_limiter` asks for a repeat. |
| `speaker_rate_unsteady` | Spot | info | The speaker's playback rate wavers: the high pilots' phase shows a rate spread (5th to 95th percentile over 0.2 s) above 400 ppm. Each rate jump shifts the high pilots across the room's narrow peaks and dips, so their levels say nothing about the phone's gain or movement, and the spot is neither compensated nor marked `phone_unsteady`. |
| `speaker_limiter` | Spot | repeat or info | With two or more speakers, only the first speaker's own sweeps make the pilots dip (2 dB or more, under 1 dB for the others), so a limiter in that speaker acts. A dip of 6 dB or more asks for a repeat, since it flattens the bass peaks. When the phone moved, which makes the pilots dip during the others' sweeps too, a dip of 6 dB or more that is 3 dB deeper than the others' counts as well. |
| `gain_control_compensated` | Spot | info | The phone's gain moved and was undone. |
| `gain_control_unchecked` | Spot | info | The pilots were too weak (under 12 dB SNR) to judge. |
| `phone_moved` | Spot | repeat | The repeats arrive over 0.3 ms apart and their 1 to 8 kHz shape changes by over 2 dB, about as much as moving to another spot. Also when the pilots fade in the silence before the sweeps and their levels move apart during the sweeps, which a moving mic causes, unless the last attempt of the spot faded too. |
| `impulse_noise` | Spot | info | A short noise hit one repeat. That repeat is left out at the affected frequencies. |
| `speaker_changed` | Spot | info | The response moves steadily by over 1.5 dB from the first to the last repeat, over at least 8 grid points between 80 Hz and 8 kHz, so the speaker re-tunes itself during the run. When the pilots had undone a gain change at that spot, that is taken back. |
| `too_noisy` | Spot | repeat, info for `weak_speaker` | More than a quarter of 63 Hz to 5 kHz has an SNR under 10 dB. The `cause` is `sudden_sounds` when impulse noise hit those frequencies, `weak_speaker` when the speaker plays them 15 dB or more below its level from 200 Hz to 2 kHz (a repeat would not help), else `steady_noise`, with the frequency range in `ranges_hz`. |
| `same_spot` | Spot | repeat | The spot matches an earlier one (`spot`): arrival within 5 µs, shape within 0.12 dB RMS from 200 Hz to 8 kHz, and early reflections correlating 0.9 or more. The phone did not move. |

The level step's **gain control self-test** (`checks.self_test`) is not an issue. It fails (`ok` is false) when a step reads more than 3 dB off its played level beyond what the room noise explains, a step drifts by over 1.5 dB within itself, or the falling steps differ from the rising ones by over 1.5 dB. It stays unchecked, with `checks.self_test` left empty, when every quieter step is buried in the room noise or the level step could not be judged.

### Supported players

A player can be measured when its volume can be set, it plays alone and it plays a URL the server hands it. The signal is handed over as a flow stream with its length, the kind of media a provider passes on to its player as the URL it is. What a player makes of that is up to its provider: DLNA sends no length for a flow stream, and Sonos loads one as a stream without length and asks for it as AAC.

The URL of a signal is withdrawn once a player was sent the whole file, or the whole encoded signal, by a request that came after the play command returned, without a range or with a range from the first byte. A request that came before that, also one that ends after it, a request for a part of the file and one with `HEAD` are the player looking at the file and withdraw nothing. So a player that looks at the file first still gets it to play, and a player that asks again at the end of the signal finds nothing to play a second time.

Only the players themselves can show three things, which are still to be tested by hand: whether a DLNA renderer that downloads the whole file while its transport URI is set asks for it again on play (it is served then), whether a renderer downloads the whole file once more after the play command, as a look at it (its next request is refused then), and whether a player whose request for the signal came before its play command returned, as the load of a Sonos speaker may, asks again at the end (that request is served once).

## Limits

- **Level-dependent chains.** A speaker or phone that changes its tone with level is only measured right at the test level (`level_dependent`).

## Code map

`music_assistant/controllers/room_correction/`:

- `controller.py`: the `RoomCorrectionController` core controller: API commands, routes and what it stores.
- `profiles.py`: the profile store, kept in memory so a stream never waits on the disk.
- `session.py`: the session class, made of the layers below.
- `session_base.py`: what every session is: its player, its state, its capture client and its events.
- `capture.py`: the capture WebSocket, the ring buffer and the clock mapping.
- `constants.py`: file names, limits, states and error codes.
- `audio_utils.py`: numeric helpers for taps and audio files.
- `player_control.py`: what a session does with its player: test signals, volume, power, mute and the music.
- `measuring.py`: the measuring steps: phone check, live level, spots, analysis and progress.
- `engine.py`: the bridge from the session to the helpers in `music_assistant/helpers/room_correction/`.
