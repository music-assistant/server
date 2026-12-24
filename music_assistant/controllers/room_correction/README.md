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
| `variant` | The version of the correction: `parametric`, `detailed`, `bass_timing` or `full_timing`, or `off` for no correction. |
| `sound` | The sound setting it was designed with: `preset`, `bass_db` and `treble_db`. |
| `options` | The design options it was designed with, each name with whether it is on. |
| `level_match_db` | The gain the profile plays with. |
| `peq` | For a parametric profile, its `bands` (channel, type, frequency, q, gain), `preamp_db` and `channel_gain_db` per speaker, null for other versions. |
| `correction` | The sample rate, channel count and delay in samples of the profile's taps, in `correction.wav` or, after a change, `correction_<N>.wav` (see [Changing a profile](#changing-a-profile)). |
| `virtual_bass_cutoff_hz` | The cutoff the profile plays [virtual bass](#virtual-bass) with, null when it plays none. A profile saved before it existed holds none. |
| `format_version` | The profile file format. |

The taps hold the whole correction, also that of the bands in `peq`, but no virtual bass. They have 1 channel for one speaker, 2 channels (one per speaker) for a stereo pair, or 4 channels for true stereo (L, R, R, L).

**Downloading a profile.** `GET /room_correction/profiles/<profile id>/correction.wav` returns a profile's taps, the current ones also after a change, `GET /room_correction/profiles/<profile id>/equalizer_apo.txt` the bands of a parametric profile without true stereo taps as an Equalizer APO configuration (its preamp without `level_match_db`, then the bands of every speaker, then a `Channel: L` and `Channel: R` block with that speaker's cut and bands). Both need a bearer token or a Home Assistant Ingress login (401 without) of a user with the `config.players.read` scope and access to the profile's player (403 without), and answer 404 for an unknown profile or a file it does not have. Neither file can hold the [virtual bass](#virtual-bass) of a profile, which no fixed filter can play, so a player that uses the file elsewhere plays the correction without it. The files do not say so, a client tells the user next to the download.

The commands:

- `room_correction/profiles/list` returns a player's profiles as `RoomCorrectionProfile` models, newest first. They leave out `player_id`, `test_volume`, `level_match_db`, `peq`, `correction`, `virtual_bass_cutoff_hz` and `format_version`.
- `room_correction/profiles/rename` renames a profile, also in the playback details of the streams that play it.
- `room_correction/profiles/delete` deletes a profile. When its player played it, the player's room correction is switched off. An edit that has the profile open ends with `unknown_profile`, and its preview with it. Files that cannot be deleted are logged as an error, and the profile may then be back after a restart.
- `room_correction/get(player_id)` returns the player's setting as a `RoomCorrectionSetting` model (`player_id`, `enabled`, `profile_id`, `unavailable_reason`). A setting whose profile is not stored counts as off. `unavailable_reason` is `multi_channel_output` while the player's own stream plays music in 5.1 or 7.1, which plays no room correction (see [The room correction stage](#the-room-correction-stage)), and null otherwise. The setting is kept meanwhile and plays again once the output is stereo.
- `room_correction/set(player_id, enabled, profile_id)` switches room correction on or off and chooses which profile plays. Switching off keeps the chosen profile.

Every change of the setting sends `room_correction_setting_updated` with the setting, and so does every save of a player's config, since that can change its `unavailable_reason`. Every change to a player's profiles sends `room_correction_profiles_updated` with the player's profiles. Errors carry their `RoomCorrectionErrorCode` in the error data as `code`. A command with an invalid value, such as a rename to a blank name, fails without one.

Each command also needs the user's access to the player it is about, as the player commands do: the player named in the command and the player that holds its profiles, or the player of the profile. A user limited to other players gets `InsufficientPermissions`, and the two events only reach users with access to the player.

A profile belongs to the player whose DSP config the player streams with. For a group of one player without DSP of its own, that is the player. When a player is merged into another one, its profiles move along. Its setting moves too when the other player has chosen no profile, and then plays there. When a player is removed, its profiles are deleted.

## The room correction stage

Room correction is a setting of its own next to the player's DSP config, stored under `room_correction/<player id>/setting`. It plays whether the DSP is on or off, DSP presets never hold it and applying one leaves it as it is. The player's own filters follow it while the DSP is on. The stream's DSP details report room correction in `room_correction_name`, never in `filters`. The state they report is that of the DSP, so it is `disabled` while a correction plays with the DSP off. Room correction does not play while grouping keeps the player from DSP (the stream's DSP details then say `disabled_by_unsupported_group`), when its profile is not stored or on a stream of more than two channels.

**Limiter.** A correction never raises a frequency above 0 dB, but it changes the shape of the waveform, so audio at full scale can peak above full scale behind it. Measured on hard limited noise and a 50 Hz square wave, that is up to +1.5 dBFS for a version that corrects the level only, +2.8 dBFS with the bass timing corrected and +4.4 dBFS with the timing of the whole range corrected. While the player's DSP is off, a limiter follows the correction as the last stage, with the settings of a Safety Limiter filter at its defaults, and the stream's DSP details list it as a Safety Limiter in `filters`. While the DSP is on, nothing is added: the chain after the correction is the user's own, with or without a Safety Limiter. The limiter of volume normalization sits ahead of the correction and keeps its own rule. It plays while the DSP is off, so a stream then has both, and with the DSP on normalization leaves the limiting to the user's chain.

A change of what the room correction plays (`room_correction/set`, deleting the profile that plays) reaches playback as a DSP save does: the streams of the player hand over to it or restart once, the clients get `player_dsp_config_updated` with the unchanged DSP config and then `player_dsp_applied` once the change is heard, and the streams that start in the next 5 minutes get the live DSP stage (see the streams controller's README). Every `room_correction/set` lets those streams get the stage, also one that changes nothing that plays. That one sends `player_dsp_config_updated` and `player_dsp_applied` at once, unless an earlier change still waits for its `player_dsp_applied`: it then sends nothing, and that event answers both.

The stage runs first, ahead of the DSP filters. On a stream at another rate than the taps it first resamples to the taps' rate. The virtual bass of the profile comes next, when it has any. Then `apad` adds as much silence at the end as the taps' delay, `afir=irnorm=-1` convolves with the taps as they are (a 4-channel profile with `pan` to L, R, R, L before it and back to stereo after it), `atrim` with `asetpts` drops the delay from the start, the level match gain follows, and the stream returns to its own rate. An impulse therefore comes out at its own sample and the stream keeps its exact length, except that a stream at another rate than the taps can end one or two frames later. A stream of more than two channels plays without room correction, whatever the profile, and a profile with more than one channel is skipped on a mono stream too. The stream's DSP details carry the profile's name.

## Stored data

Profiles live under `room_correction/` in the Music Assistant storage folder:

| Path | Content |
|---|---|
| `profiles/<profile id>/profile.json` | A profile, as listed above. |
| `profiles/<profile id>/correction.wav` | The profile's taps at their own rate, as 32 bit float, until their first change (see [Changing a profile](#changing-a-profile)). |
| `profiles/<profile id>/room.json` | What the profile can be designed again from. |

The test signal a measurement session plays lies in the folder of that session, `room_correction/sessions/<session id>/` in the cache folder, while it plays, next to the taps of the versions the session previews. The folder is removed when the session ends, and the server clears all of these folders when it starts. A session that keeps its recordings has its folder in the storage folder instead, see [Kept recordings](#kept-recordings).

The setting lives in the Music Assistant config under `room_correction/<player id>/setting`, removed with the player. The profiles are read once when the server starts. An entry is skipped with a warning that names the reason when its `profile.json` is unusable or of a newer `format_version`, or when its taps file (`correction.wav`, or `correction_<N>.wav` after a change) is missing, unreadable, of another format than `profile.json` names, longer than 20 s, silent or holds values that are no numbers. Any other error while reading an entry skips it the same way, and a profiles folder the server cannot list leaves it without profiles.

## Measurement sessions

A session measures one player with a microphone, usually the one in a phone. A client (the Music Assistant frontend or the companion app) starts it, follows it through its events and sends its commands, and a capture client streams the microphone to the server. A command that changes something needs the `config.players.write` scope, one that only reads the `config.players.read` scope. Each command also needs the user's access to the session's player and to the player that holds its DSP, as the player commands do, and is refused with `InsufficientPermissions` without it. Ending a session only needs access to the session's player, so a user can end their own session also after the player was grouped under a leader they may not use.

### Starting a session

`room_correction/session/start` returns the session as a `RoomCorrectionSession` model. Every other `session/` command returns it too, except that `session/list` returns a list of them, and `session/cancel` and `session/discard` return nothing. Every `room_correction_session_updated` event carries it, with the session id as its object id. The start sends the first one. A user who is limited to some players gets the events of the sessions of those players only. The start takes:

- `player_id`: a session measures one player that plays alone. A group player, a player that is grouped or synced with others and a player whose streams take the DSP settings of another player fail with `grouped_player`: ungroup the player first. A player whose own stream plays music in 5.1 or 7.1 fails with `multi_channel_output`, as its correction would not play: set its output channels to stereo first. A multi-channel player, such as a stereo pair that is one player, is measured as one player.
- `mode`: `seat` or `room`.
- `replace`: a player that has a session refuses the start with `session_exists` and the session's `session_id` in the error data. With `replace` the start ends that session instead, which reports `replaced`.
- `volume`: the volume the test signals play at. It starts at `QUIET_START_VOLUME`, so the first signal never plays loud, and a volume given at the start is capped at `TEST_VOLUME_CAP`. `session/set_volume` can raise it to any volume. A player without volume control fails with `no_volume_control`.
- `mono`: measure the player as one speaker even when its output is stereo, see [Measuring](#measuring). Off by default.
- `keep_recordings`: keep the recordings of the measurement, see [Kept recordings](#kept-recordings).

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
| `computing` | The spots still analyzed finish, then the spots are combined and the versions designed. |
| `result` | The versions can be previewed, changed and saved. |
| `applied` | A version of this session was saved as a profile. |
| `failed`, `cancelled` | The session ended. Its `error` says why. |

### Capture clients

A capture client holds an authenticated WebSocket on `/room_correction/capture` of the Music Assistant webserver and streams mono audio for as long as the session runs. The server keeps the last `CAPTURE_RING_SECONDS` of it in a ring buffer and maps its own clock to sample positions, so the client never decides when a recording starts. A session has one capture client: a new one takes over and the earlier one is closed. No more than `CAPTURE_MAX_CLIENTS` capture at a time on the server, a client beyond that is refused. When the client of a waiting session disconnects, the session goes back to `waiting_for_mic`. A client that disconnects gives up the audio it sent at once, so only connected clients hold any.

- **Platforms:** `android` and `ios` (the companion app) and `desktop` (the desktop app). Any other platform is refused.
- **Handshake:** an `auth` message with a token (left out for Home Assistant Ingress connections), then `hello` with the session id, the sample rate (`MIN_CAPTURE_SAMPLE_RATE` to `MAX_CAPTURE_SAMPLE_RATE`), `channels: 1`, the format (`f32le`, `s16le` or `s24le`, all little endian, `s24le` with each sample packed in 3 bytes), the platform and the device model, of which `CAPTURE_MODEL_MAX_CHARS` characters are kept. A session that has ended is refused with `unknown_session`. The server answers `ready`. The user needs the `config.players.write` scope and access to the session's player and to the player that holds its DSP. A refused client is closed with code 4001 and the reason.
- **Timing:** the server maps its clock to samples by the earliest arrival of recent frames (those of the last `CAPTURE_ANCHOR_WINDOW_SECONDS`, `CAPTURE_ANCHORS_MAX` at most), since network delay only makes frames late. A client that sends `"timestamps": true` prefixes every frame with its capture time. The server then fills a gap of `CAPTURE_GAP_MIN_SECONDS` or more with silence (a buffer the capture pipeline dropped).
- **Audio:** the server sends `level` messages to the client `LEVEL_MESSAGES_PER_SECOND` times a second and updates the session's level meter (`capture.level_dbfs`) every `LEVEL_METER_INTERVAL_SECONDS`. The client also gets every session update as a `session` message, and `done` once the session is cancelled. After that the server closes the connection and lets go of the audio it held.

## Measuring

The server plays test signals on the player, cuts their recordings out of the capture client's audio and analyzes them. A session walks through a fixed order of steps, one command per step. The measurement engine (`music_assistant/helpers/room_correction/`) is plain numpy and scipy code with no Music Assistant state. Its calls block for up to a few seconds, so the session runs every one of them in a worker thread, and the controller loads the engine only when the first session needs it. Only one analysis runs at a time on the whole server, whatever the session, the checks of the phone check included, and a spot takes about `REFERENCE_SPOT_ANALYSIS_SECONDS`. An analysis that is cancelled keeps its turn until its thread is done, since nothing stops a thread.

The session measures the channels the player plays a stereo stream on: `FL` and `FR` when the output channels of the protocol that renders its audio are stereo and the session was started without `mono`, otherwise one channel, `ALL`. A 5.1 or 7.1 choice counts as stereo when the player gets a stereo stream for it, because the codec it plays music in does not carry that layout. A 1.1 multi-channel player (a center speaker with a subwoofer) is one channel too, since both of its channels play from the same speakers. `mono` is for a speaker that plays a stereo stream from one driver. It is a choice of the measurement, not of the player, so each measurement makes it again.

`session/cancel` on a session that measures stops what it plays and gives the player back as it was. An idle close does the same, but leaves the music off. While the session's player is grouped or synced with others, `measure` and `level/start` are refused with `grouped_player`, since a test signal would take the player out of its group, and while its own stream plays music in 5.1 or 7.1 with `multi_channel_output`. A step checks the grouping again right before it stops the player and right before it plays, and a test signal that plays when the player joins a group ends its step. Either way the step ends with `grouped_player` and the group keeps its player.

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
| `can_finish` | At least one spot is kept, none waits for a repeat and the session is idle or waits for a microphone. |

### Steps and what the user does

1. **Connect a microphone.** The user opens a capture client for the session. The session moves from `waiting_for_mic` to `ready`. When the client disconnects during an idle state, the session goes back to `waiting_for_mic`.
2. **Live level step (optional).** `room_correction/session/level/start` plays pink noise on all speakers for up to `LIVE_LEVEL_SECONDS`. Every `LIVE_LEVEL_UPDATE_SECONDS` the server judges the last `LIVE_LEVEL_WINDOW_SECONDS` of recording against a sample of the room of `LIVE_LEVEL_FLOOR_SECONDS` taken before the noise, and reports it in `live_level` with its `snr_db` and a `hint`: `too_loud`, `not_heard`, `too_quiet` or `good` (`live_level_check` in `checks.py` holds the limits). Until the speaker is first heard, no hint is reported for as long as a recording runs past its signal (see [Start delay](#what-happens-on-the-player-during-a-step)), as the player may still be starting. The user changes the test volume with `room_correction/session/set_volume` while it plays. The noise stops when its time is up (`timed_out`), on `level/stop`, or when the user sends `measure`, which then runs the phone check.
3. **Phone check.** The first `room_correction/session/measure` runs it. Once the player reports it stopped what it played, the phone records `QUIET_CHECK_SECONDS` of silence (the quiet check). While it records, the session shows `checks.quiet_live` with, once an earlier check measured the sweep level, a mark below it (`limit_dbfs`) that the noise should stay under. Then the player plays the level step: a timing marker, then the same stretch of pink noise at the levels of `LEVEL_STEPS_DB`. From this the server checks that the recording follows the played levels (the gain control self-test), measures the signal to noise ratio (SNR) per octave, sets the sweep level and picks the pilot tone frequencies. The session reports `checks.quiet`, `checks.level` with a `hint` of `too_loud` or `too_quiet` when another test volume would measure better (none after a `recording_hiccup`, which tells nothing about the volume), and `checks.self_test`. When an issue asks for a repeat, the user can change the volume and measure again, or go on with `continue_anyway`.
4. **Spots.** Each further `measure` plays the test signal at the current spot. While it plays, the session reports which sweep plays (`sweep`). Once the recording ends, the spot is `analyzing` and the session moves on to `spot_done`, so the user can measure the next spot while the server analyzes this one. Analyses run one at a time in recording order, each against the spots kept before it. After its analysis the spot is either kept (`ok`) or marked `repeat`, with the spot's issues in `issues`. A `repeat` spot comes first: `next_spot` points at the lowest one once nothing records, with its issues in the session's `issues` until the next step or change clears them, and the user measures it again, skips it with `skip_spot` (status `dropped`) or keeps going with `continue_anyway` (status `failed`). Only the seat plays an extra quieter sweep per speaker, the level check. `room_correction/session/measure_again(index)` makes a kept spot the one to measure next while no spot waits for a repeat, for example after a `phone_unsteady` note. Its next measurement replaces it.
5. **Finish.** `finish` is possible while no spot waits for a repeat and at least one spot is kept or analyzing, also after the capture client disconnected. In `computing` the session first waits for the analyses still running. When one of them asks for a repeat, the session goes back to `spot_done` at that spot, with the test volume still set. Otherwise the player gets its volume and its music back, and the session combines the kept spots and designs the versions, and moves to `result`. Reaching the last spot (`spots_max`) finishes the same way.

After the last spot (`spots_max`) nothing is left to measure: `can_measure` and `can_skip` are false, and `measure` and `skip_spot` are refused with `invalid_state`. The result is computed then, see [Result](#result).

The test volume can change until the first spot is recorded and not refused. Changing the volume clears the phone check, so it runs again. Nothing changes the volume between spots.

### What happens on the player during a step

Every step that plays a signal stops the player and waits until it reports stopped, for `PLAYER_STOP_TIMEOUT_SECONDS` at most, switches its DSP and its room correction off in memory (`set_dsp_bypass`, nothing is stored), and plays a file with `SIGNAL_LEAD_IN_SECONDS` of silence in front of the signal (`LIVE_LEVEL_LEAD_IN_SECONDS` for the live level step, which samples the room in it). So the loudness filter, every other DSP filter and a profile that plays never color a test signal. After each step, also when it fails or is cancelled, the player gets its DSP and room correction back and is stopped. Its queue would take the test signal for its own item, so from right before the signal until the player reports that it stopped the queue follows no report of the player (`changing_hands` of the queue controller). It follows its player again earlier when it starts playback itself, when someone else or a group takes the player, and when the session ends. A queue that was paused or stopped, or that played and is not resumed, so keeps its item and position. Only a player that takes longer than `PLAYER_STOP_TIMEOUT_SECONDS` to stop the music itself, and reports it once the signal plays, can move the position ahead by that time.

The first step takes the player over: the session keeps what the player played and stops it. Before a signal plays, in this order, a player that is switched off is switched on (without its auto play on power on), a muted one is unmuted and the test volume is set, each only where needed. The session keeps what it changes just before it sends the command, so a player that is still starting up when the session is cancelled is switched off again. The test volume stays for every later step.

From the takeover until it gives the player back, the session watches the player. Playback the session did not start is someone else's: other media than the test signal, the earlier music named again after the player had named the signal, or anything that plays between two steps. After a stop, a player may report once more that it plays what it played before, so that counts only once it lasts (`RESUMED_CHECK_SECONDS`). The step that runs then ends with `playback_failed` and stops nothing anymore. The session never stops such playback and puts nothing back on that player, not the volume, the mute, the power or the music, and its next step takes the player over anew. Such playback that starts during a step may start without the DSP and room correction, so the session hands both to it as it lets go of the player (`follow_dsp_change`), which restarts it once on a player that restarts for a DSP change, unless the player has neither of them on. The session goes by what the player reports, so a player that never names the test signal as its media cannot show that its earlier music was started again while a signal plays.

Once measuring ends, the server waits until the player reports it stopped playing, for `PLAYER_STOP_TIMEOUT_SECONDS` at most, and then puts back what the session changed: the volume when it set one, the mute and the power. A player that is grouped by then stays on, as switching it off would take it out of its group. When the switch on was cancelled or failed, the session waits up to `PLAYER_POWER_ON_TIMEOUT_SECONDS` for the player to report it on, as one that still reads off takes no switch off, and a player that came on but is not reachable is switched off at its power control. When the player's queue was playing at the takeover, its item resumes at the position it was at (a radio station from its live stream), and another source that played is asked to resume as `players/cmd/resume` does. That is best effort: a source whose plugin ended its own session when the player stopped, as Spotify Connect does, has nothing left to resume. Nothing resumes when the session closes as idle or the server stops, or on a player that is grouped by then.

**Start delay.** A player needs time between asking for a signal and playing it: to buffer, to wake an amplifier, to line up with a group clock. The recording starts when the signal is first asked for on the stream server, or once it is encoded for a player that needs to know its length, less `SIGNAL_HEAD_MARGIN_SECONDS`, or when the play command returned if nothing asked for it within `SIGNAL_FETCH_WAIT_SECONDS`. Until a recording heard a timing marker, it runs `SIGNAL_TAIL_SECONDS` past the end of its signal, which is as late as the analysis looks for the marker (`MAX_LATENCY_S` in `checks.py`): a start delay of up to 10.5 s, which is that search less the margin and the lead-in, is measured, and a longer one reports `speaker_not_heard`. From then on the session keeps the start delay of every phone check and spot that heard its marker (how much later than scheduled the marker arrived, less the margin and the lead-in), also of a recording that ended before its signal did. The next recording runs past its signal by the longest delay seen, plus the difference between the longest and the shortest, plus `SIGNAL_TAIL_AFTER_DELAY_SECONDS`. So a recording that was cut short gets a longer one when it is measured again. The sweep the session shows and the volume change of the level check follow the latest delay.

The signal is served from the stream server under `/room_correction/<protocol id>/<token>.<codec>`, which players reach without credentials. The id is that of the protocol that plays the signal, as in the URL of a queue stream: MusicCast tells by it that the server plays on it. The token is random, and the URL is withdrawn after the step, or earlier as [Supported players](#supported-players) tells. The media handed to the player is a flow stream that names the signal's length. The file has a sample rate and bit depth the player takes: the rate the signal is rendered at (`ANALYSIS_SAMPLE_RATE`) and 24 bit where the protocol that renders its audio supports them in the codec it is sent, else its highest supported rate below that, and 16 bit where it takes no more. A signal at another rate is resampled as a stream would be. A player that fetches its audio over HTTP gets it in the codec of the playback quality setting of that protocol when that is `flac`, `wav`, `mp3` or `aac`, else in the first of these the protocol plays, else in `flac`. AirPlay, Snapcast and Sendspin players get `flac` at every playback quality, as their provider takes PCM from the server and decodes the signal itself. A player that fetches its audio over HTTP and plays none of the four cannot be measured. The signal is encoded with the settings of a queue stream, and sent as the file itself for `wav`. A player that needs to know the length of what it plays (`PlaybackQuirk.REQUIRES_CONTENT_LENGTH`) is sent it once all of it is encoded, with its length, as for announcements. MP3 and AAC carry no bit depth. They change the measured responses and the corrections by 0.02 dB or less, and their encoder delay of about 22 ms is part of the start delay the timing marker finds. Some players ask for the URL under another extension (Sonos for example under `.aac`), so only the token part of the path is matched, and the signal is sent in the codec the extension names, or in the one picked above for an extension that names none of these. The signal is no queue stream: a player that fetches its audio over HTTP reads the file or its encoding as it is, and a provider that takes PCM from the server gets it decoded without any pacing. So a measurement does not depend on how the server paces a stream, and the recording window above covers whatever the player buffers before it starts.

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

## Result

`room_correction/session/finish` computes the result from the spots measured so far, and reaching the last spot (`spots_max`) does so on its own. One measured spot is enough (`MIN_SPOTS_FOR_RESULT`). The spots are combined and every version is designed, which takes about `REFERENCE_COMBINE_SECONDS` and `REFERENCE_DESIGN_SECONDS` with every core busy, one such computation at a time on the whole server. The session's `progress` then names the stages `combining` and `designing`, with the fraction of the whole computation and `step_seconds_left` for the current stage. Designing also runs while music plays: the versions the user is likely to pick next are designed in the background of a result, and a change of the sound or the options designs again during a preview.

Once the result is computed, the capture client gets `done` and is closed, and a capture client that connects to a session with a result is refused with `invalid_state`. `session/cancel` is refused with `invalid_state` on a session that holds a result: `room_correction/session/discard` gives the result up, in any state of the session, and every client gets the update with state `cancelled`. An idle close leaves the result of a measurement alone and only ends its preview. An edit session closes instead, see [Changing a profile](#changing-a-profile). In `result`, grouping the player ends the preview and sets the session's `error` to `grouped_player` until the player plays alone again, and `session/preview` is refused with `grouped_player` meanwhile. A save of the player's config that makes its own stream play music in 5.1 or 7.1 does the same with `multi_channel_output` until the output is stereo again, and ends a blind block. Meanwhile `session/preview` and `blind/start` are refused with `multi_channel_output`, also for a result measured before the output changed. Changing the design, ending the preview, saving and discarding stay possible.

### Combining spots

`combine_spots` in `combine.py` turns the kept spots into one room response per speaker:

- Spots with a blocking issue are skipped. From 3 spots on, a spot whose response shape (normalized to its 500 Hz to 2 kHz level) strays far from the median shape between 100 Hz and 5 kHz is dropped as an outlier, and the session shows it with the status `dropped`. When the speakers together leave fewer than two spots, all of them count.
- The rest are brought to the same 500 Hz to 2 kHz level, one gain per spot for all its channels, and power averaged after 1/6 octave smoothing. Each frequency skips the spots whose SNR there is under 10 dB, unless no spot reaches it, so a spot noisy only in the treble still counts in the bass. The seat counts double in seat mode. From 5 spots on, the highest and lowest spot are left out at each frequency, never the seat in seat mode.
- Delay and level come from the seat, or the median of the spots when the seat was not kept.

Each frequency gets a **confidence** from 0 to 1, the product of four parts:

| Part | Full at | Zero at |
|---|---|---|
| SNR, worst spot counted at that frequency | 25 dB | 10 dB |
| Spread of the response shape over the spots counted there | 3 dB | 6 dB |
| Microphone trust for the capture path (table below) | | |
| Linearity from the seat's level check, where measured | same response at both levels | 3 dB difference in shape |

| Capture path | Used when | Trusted fully | Corrected up to |
|---|---|---|---|
| `native` | Phone or desktop without calibration | 60 Hz to 4 kHz, fading to 0.3 at 6 kHz and 0 at 8 kHz, 0.5 at 30 Hz | 8 kHz |
| `calibrated` | Any capture with a calibration file | 30 Hz to 16 kHz, 0.8 at 20 Hz, 0.7 at 20 kHz | 16 kHz |
| `ignore_mic_limits` | The `ignore_mic_limits` option | 20 Hz to 20 kHz | 20 kHz |

The correction follows the confidence: at confidence 0.5 a frequency gets half its correction. A frequency counts as **corrected** when every channel gets at least half its correction there, after the confidence and the taper at the ends of the range. The result's `summary` gives, for the selected version, the first and last corrected frequency as `corrected_range_hz` and the runs inside it that are not corrected as `unchanged_ranges_hz`, each given by the corrected frequencies on either side of it. `off` corrects nothing, so its `corrected_range_hz` is null. With fewer than 3 combined spots, the spread cannot tell a peak at one seat from a room mode, so the result is **quick** (`quick` in the result): confidence above 300 Hz is set to 0 and only the bass is corrected. The `full_range` and `strong_correction` options lift that limit.

### What it corrects

#### Target curve

The correction aims for a target curve, not a flat line: a low shelf of +3 dB at 105 Hz (Q 0.7) and a tilt of -0.6 dB per octave around 1 kHz. The target is moved up or down to the confidence-weighted level of the measured response from 300 Hz to 3 kHz. A result measured with a phone, without a calibration file or `ignore_mic_limits`, takes that level from 300 Hz to 1 kHz instead, and above 1 kHz its target follows the measured response's 1 octave mean, faded in up to 1.6 kHz. A phone's capture path can read the broad treble a few dB off, so there only what is narrower than about an octave is corrected, and the broad balance is left to the treble setting. The measured response is smoothed first, at 1/6 octave up to 300 Hz, widening to 1/2 octave from 1 kHz.

**Sound setting.** The result's `design.sound` picks the target: a preset and a bass and treble gain on top. The presets differ in tilt only. `reference` is the target above. `neutral` keeps the speaker's own slope above 300 Hz instead: the slope all channels share from 400 Hz to 4 kHz, limited to -1.5 to 0 dB per octave. `warm` and `bright` follow that slope 0.4 dB per octave darker and brighter. They follow it only in a result of 3 spots or more measured with a calibrated mic or designed with `ignore_mic_limits`, since a phone's own tilt reads as the speaker's slope. Otherwise they keep a fixed tilt of -0.6, -1.0 and -0.2 dB per octave, and `neutral` designs the same as `reference`. A phone's mic reads the broad treble a few dB off, so above 1 kHz its target follows the measured response's 1 octave mean and a tilt there changes nothing. With a phone's mic `warm` and `bright` therefore design like `neutral` with a tilt of -0.4 and +0.4 dB per octave on top: a low shelf at 150 Hz and a high shelf at 3 kHz (both Q 0.5) of 1.7 dB and opposite gains, which play like the bass and treble shelves below. The result's `follows_speaker` says which applies for the current options. While it is false, `reference` turns into `neutral`, also when a stored result or profile opens with it, so clients offer one of the two. The tilts stay within the 0 to 8 dB bass to treble fall listeners preferred in Toole's and Olive's in-room tests. Their preferred curve (about +6 dB of bass shelf and -2 dB of treble shelf) lies within about 1 dB of `reference`. `bass_db` adds a low shelf at 100 Hz and `treble_db` a high shelf at 8 kHz (both Q 0.7), each from -15 to +15 dB in steps of 1.5 dB. They are plain shelves on top of the correction, not part of the target: the limits below and the trusted range do not hold them back, and the level the target is moved to is taken without them. A bass boost stops at the speaker's low limit: a second low shelf of the opposite gain (Q 1.0) at the limit undoes it. A bass boost is left out on a speaker that processes its own bass, or whose low limit lies above 100 Hz. A bass cut is never left out. The headroom covers their boost like any other, the treble shelf up to its full gain above 20 kHz, so a setting above about 6 dB plays quieter than the other versions even after the level match.

The low end of the corrected range is found by walking down from 1 kHz until the response stays more than 6 dB below the level of the decade above it, up to 2 kHz, for a full octave, which is where the speaker rolls off (a dip from a reflection recovers within an octave). A small speaker stops playing far above the bass, so the search starts that high. The treble is left out because phones read it up to 18 dB too loud, next to which everything below looks like a roll-off. Only a speaker that is down already at 1 kHz is searched again over the whole range, from an octave under its top. The range never goes below 25 Hz. The range ends at the top frequency of the capture path. The correction fades out at both ends. Under the speaker's roll-off only cuts do, nothing is boosted there.

| Range | Deepest cut | Largest boost |
|---|---|---|
| Below 300 Hz, where room modes dominate | -12 dB | +3 dB |
| From 300 Hz | -3 dB | +2 dB |
| From 300 Hz with `strong_correction` | -8 dB | +3 dB |
| A dip lifted with `dip_lift` | as above | +6 dB |

**Dip lift.** With the `dip_lift` option a dip may be lifted by up to 6 dB where it is at least 3 dB below the response's own level over 2 octaves around it, for at least a third of an octave, with a confidence of 0.8 or more. The boost there is the dip's depth minus 3 dB. A narrow dip, or one the spots disagree on, keeps the usual limit. It needs 3 spots or more, otherwise it changes nothing.

#### Versions

| Version | What it changes | Filter | Latency |
|---|---|---|---|
| `off` | Nothing | none | 0 |
| `parametric` | Level per frequency | Parametric EQ | 0 |
| `detailed` | Level per frequency, closer to the measurement | FIR, minimum phase | 0 |
| `bass_timing` | As `detailed`, plus the bass arrives in time with the rest | FIR with all-pass | 60 ms |
| `full_timing` | As `detailed`, plus timing over almost the whole range | FIR with all-pass | 60 ms |

The API, the stored profiles, the stored results and the engine name a version by its `RoomCorrectionVariant`.

**`parametric`** fits peaking bands per speaker to the desired correction: up to 10 bands placed one by one where the weighted error is largest, kept while each cuts the error by at least 1 % of where it started, then refined together. Below 300 Hz cuts may be narrow (Q 0.5 to 8) and boosts stay broad (Q 0.5 to 2). From 300 Hz every band stays broad (Q 0.4 to 1.4). When the corrected range ends at the speaker's roll-off, the refinement lets the bands boost at most a fraction of a dB under it, so the skirt of a boost does not reach where the speaker cannot play. With `respect_speaker_bass` it does the same where the speaker processes its own bass. Bands under 0.5 dB are dropped. The preamp takes back the largest boost of any speaker as headroom. A profile stores it as the impulse response of its bands, see [Profiles](#profiles).

**`detailed`** is a **finite impulse response (FIR)** filter, a filter given as a list of samples the audio is convolved with, here 16384 taps. It is **minimum phase**: of all filters with this level response, it delays the sound the least, so it adds no latency and no sound before the original. It follows the desired correction exactly instead of fitting it with bands, and boosts nothing under the speaker's roll-off or, with `respect_speaker_bass`, where the speaker processes its own bass.

**`bass_timing`** and **`full_timing`** add one **all-pass** filter after the detailed one, a filter that changes timing without changing the level. It removes the group delay (how late each frequency arrives) that all spots and both speakers share, relative to 2 to 8 kHz: from 35 to 150 Hz for the bass timing, from 35 Hz to 16 kHz for the full timing. The same all-pass is used for every speaker, which keeps them in phase with each other. It works with a 60 ms **modeling delay**, a fixed delay built into the filter so it can act on sound that arrives late, which is why the timing versions delay the audio by 60 ms. The playback stage takes that delay out again, see [The room correction stage](#the-room-correction-stage). Sound before the main pulse (pre-ringing) is limited to 2 periods per frequency. The result's `timing` reports per speaker how late the 40 to 150 Hz bass arrives after 2 to 8 kHz, before (`before_ms`) and with each timing version (`after_ms`).

In the FIR versions the taps carry the headroom for the largest boost. No version raises a frequency above 0 dB, yet a correction changes the shape of the waveform, so audio at full scale can peak above full scale behind it: measured on hard limited noise and a 50 Hz square wave up to +1.5 dBFS for a version that corrects the level only, +2.8 dBFS for the bass timing and +4.4 dBFS for the full timing. The playback stage limits after the correction, see [The room correction stage](#the-room-correction-stage).

**When the timing versions are offered.** They are offered whenever the room allows them. The result's `variants` says for each version why it is not offered, in `not_allowed`, checked in this order:

| Code | When |
|---|---|
| `room_mode` | A room session, since an all-pass only helps near the seat it was designed for. |
| `quick` | A quick result from fewer than 3 spots, without `full_range` or `strong_correction`. |
| `phase_unusable` | No combined spot had usable phase, so the timing versions were not designed at all. |

A `room_mode` or `quick` refusal also leaves the `timing` field empty. `off`, `parametric` and `detailed` are always offered.

#### Centering at the seat

Each speaker's correction aims for the target at that speaker's own level, so a speaker that plays 2 dB louder at the seat still plays 2 dB louder after the correction, and the phantom center between the two speakers sits off center. About 3 dB, or 0.23 ms in arrival, moves it a quarter of the way toward one speaker.

In a `seat` session that measures `FL` and `FR`, every version except `off` cuts the louder speaker by the level difference the correction leaves: the difference between the two speakers' target levels (the confidence-weighted level from 300 Hz to 3 kHz, or to 1 kHz for a phone, that the target is moved to). The quieter speaker is never boosted. `parametric` carries the cut as the preamp of that speaker (`per_channel_preamp`), the FIR versions in their taps, and pair cancel keeps it. A `room` session has no one seat to center on, so each speaker keeps its own level there.

In a `seat` session every version except `off` also holds the speaker that arrives first back by the arrival difference, rounded to whole samples, when that difference is from 0.1 ms to 3 ms. A larger difference is taken as a measuring error. The delay is added to the taps before any pair cancel feed, so `correction.wav` includes it. The Equalizer APO export leaves it out.

The result's `centering` field reports what was found, `null` unless the session measured just `FL` and `FR`:

| Key | Meaning |
|---|---|
| `level_db` | FR minus FL level in the combined response before centering, in dB, positive when FR plays louder. |
| `delay_ms` | FR minus FL arrival at the seat, in ms, positive when FR arrives later. |
| `delay_applied` | Whether the versions hold the earlier speaker back by `delay_ms`. |

#### Cutting ringing bass modes

A **room mode** is a bass frequency at which the room resonates, so it plays louder and keeps sounding after the music stops. `modes.py` finds modes that ring alike at every spot and gives each a narrow cut, used by every version except `off` while the `ringing_correction` option is on (the default).

A channel needs at least 3 spots, since a peak found at one or two spots is often specific to that seat. A peak between 30 and 300 Hz then qualifies when:

- it stands at least 6 dB out of the averaged spots (searched on a 0.05 Hz grid, peaks at least 3 Hz apart),
- its frequency agrees at every spot within 0.3 Hz or a quarter of its bandwidth, whichever is wider, unless another channel's mode lies within 2 Hz. In a `room` session, whose spots lie far apart, a whole bandwidth is enough, and the bandwidth is the median of each spot's own peak, since averaging spots whose peaks differ widens it,
- below 70 Hz it also stands 6 dB over the bass median at every spot, so a dip next to it at one seat does not read as a mode,
- its decay time from the peak's bandwidth and from the measured decay slope agree within 25 %,
- it rings longer than 0.3 seconds (T60, the time to fall 60 dB) at the median spot, since all spots share one cut,
- and the cut actually shortens its decay at the spots.

The cut is a peaking band that replaces the mode's decay with a 0.2 second one: its gain is 20 log10(0.2 / T60), at most -12 dB, with a Q set by the decay. `parametric` adds it as a band with exactly that Q, and the FIR versions take it into their level exactly. The rest of the correction is fitted to what the cut leaves. The modes come from every combined spot's IR, also when phase is unusable. The result's `ringing` list has one entry per mode, the same mode of both speakers (within 2 Hz) merged: the frequency (`freq_hz`), the speakers (`channels`) and the longest median time to fall 20 dB before and after the cut (`before_s`, `after_s`). The list stays the same when `ringing_correction` is off.

#### Pair cancel

`pair_cancel.py` looks for modes the two speakers of a stereo pair could cancel together: a band-passed copy (Q 4 at the mode) of one speaker's input is also played by the other speaker, with the level and delay that cancel the mode's ringing at the spots. It needs:

- both `FL` and `FR`, with at least 3 spots with usable phase, the same count for each,
- a mode found for `FL` with a mode for `FR` within 2 Hz,
- and a stable relation between the two speakers at that frequency: over the spots, the ratio of their mode tails (0.15 to 0.35 s after the direct sound) varies by at most 1 dB and 10 degrees.

For each speaker it tries feeding 0, 50, 70, 85 or 100 % of the cancelling signal, each with a cut made shallower by what the cancelling removed, and keeps the best score: the time the mode takes to fall 20 dB, minus 10 ms per percentage point of 20 to 300 Hz energy that arrives within 20 ms of the direct sound. A mode counts when the design is stable, some share is above 0 and the cancelling feed is at most 3 dB louder than its input at any frequency (`MAX_FEED_GAIN_DB`), since a louder feed costs more level than the cancelled mode is worth.

Pair cancel is the `pair_cancel` design option, listed in `available_options` while the result holds such a mode. It is refused with `no_pair_cancel` when the result found no such mode (always the case for a one-channel measurement). A version is then designed with the shallower joint cut at each cancelled mode instead of its full cut. The all-pass of the pair's timing versions is designed while the result is computed, so it is ready when asked for. The version's taps and the cross-feed become one 4-channel "true stereo" impulse response, with the paths left to left, right to right, right into the left speaker and left into the right speaker. Each path is the correction of the speaker it starts from, followed by a unit impulse on the direct paths or the cancelling feed on the cross paths, so a cross path carries the same alignment delay as its source. The version's response after correction, and with it the level match, includes what the cross-feed changes at the measured spots, each speaker alone, power averaged over the spots at 1/6 octave. `off` stays fully off, pair cancel never plays alone.

#### Virtual bass

A small speaker cannot play the lowest notes. Virtual bass adds overtones of them, from which the ear fills in the note itself. The music keeps the bass the speaker still plays. It is the `virtual_bass` option, which plays next to the correction and is no part of it: it changes no design, so switching it keeps the taps, the responses and the level of every version. The version `off` never plays it.

**When it plays.** `bass_limit_hz` in `target.py` tells where the bass of a speaker ends: the frequency below which its response stays 6 dB down for an octave. The channel that plays deepest counts, so one good speaker of a pair is enough to leave it out. At 80 Hz or higher the option is offered, and a new result starts with it on. The overtones are those of the notes below that frequency, or below 250 Hz for a speaker that ends higher, since they would reach far into the voices otherwise (`VIRTUAL_BASS_CUTOFF_HZ` holds both limits). Any other result does not offer it, and its `default_options` say false, also when no roll-off was found. A set with a subwoofer neither offers nor plays it, in any of its speakers, since the subwoofer plays those notes itself. `get_player_output_plan` leaves it out of the profile, preview or blind sound it plays there, which can still hold it from before the subwoofer came to the set. The limit is read from the response up to 2 kHz only: a phone can read the treble so much too loud that a bookshelf speaker looks as if it ended at 4 kHz.

**A saved profile** holds the cutoff it plays virtual bass with in `virtual_bass_cutoff_hz`. A missing or unusable value means none, so a profile saved before virtual bass existed sounds as it always did. The cutoff also decides whether `virtual_bass` is on when the profile is listed or edited, whatever its stored `options` say. An edit keeps the cutoff of the profile. A profile without one is edited with the option off, while `default_options` say what a new measurement of the speakers would get.

**How it sounds.** `virtual_bass_params` in `helpers/dsp.py` builds it from FFmpeg's own filters, ahead of the taps and at their rate:

- The cutoff is the limit of the speaker, at most 250 Hz. The notes below it are summed to mono and split at half the cutoff. A level follower scales each half to a peak of 1, a polynomial turns it into overtones (3 to 6 times a note of the lower half, 2 to 5 times one of the upper half), and the level is put back, a little stronger for loud bass than for quiet bass. The overtones between the cutoff and 3.7 times the cutoff are added to both sides.
- The filters hold the overtones back by 1.5 periods of the cutoff, 12 ms at 120 Hz. The music waits for them, and that time is trimmed off at the start, so the stream keeps its timing and its length.
- FFmpeg evaluates the polynomials for every sample, which costs about 2 % of a core of an Apple M series processor at 48 kHz.
- A stream with more than two channels plays without it.

**Loudness and peaks.** The loudness match does not count it. With two songs and cutoffs of 80, 126 and 250 Hz it made the music 0.1 to 0.6 dB louder. Its peaks rose by up to 3 dB, and to +4.8 dBFS with one song mastered up to full scale, which is an example and not a limit. While the player's DSP is off, the limiter behind the correction takes the peaks off. While it is on, that is left to the user's own chain (see [The room correction stage](#the-room-correction-stage)).

#### What a filter cannot fix

Some problems are the room's, and a filter cannot fix them. `advice.py` finds them, and the result carries what its model has a place for:

- **`reflections`:** a reflection between 0.7 and 20 ms after the direct sound (500 Hz to 8 kHz), at most 10 dB below the direct sound and 6 dB over its surroundings, at half of the spots or more, from at least 3 spots. Its delay may shift by up to 1.2 ms between spots, since it moves with the microphone. Spots whose early sound is not at least 15 dB below the direct sound in the median are skipped. Each entry gives the extra path length in cm (`extra_cm`, 34.3 cm per ms), the speakers it follows (`channels`: one of `FL` and `FR` when it is 6 dB stronger there, else every measured speaker) and how many of the spots showed it (`spots` of `spots_total`), at most 4 surfaces, the strongest first. Reflections come only from the desktop app and the phone apps, hand-held spots included.
- **`speaker_bass`:** true when the speaker was seen to process its own bass: the seat's quieter sweep changed the response shape in the bass, or a limiter in the speaker ducked the pilots. That also counts when the seat is left out of the average as an outlier. The `respect_speaker_bass` option then decides whether the bass is lifted there.

The result also carries `early_sound`: per speaker the 500 Hz to 8 kHz energy at the first kept spot, usually the seat, from 0 to 25 ms after the direct sound in 0.1 ms steps (`ms`, `db`), in dB relative to the direct sound.

### Design options

The result's `design.options` change how every version is designed, except `virtual_bass`, which plays next to it. They start at their defaults (`default_options` in the result) and are chosen on the result, not per player. A command that names an option the server does not know is refused. The result's `available_options` lists the options that can change its design now, in the order clients show them: `full_range` only below 3 spots, `strong_correction` and `ignore_mic_limits` always, `ringing_correction` only with ringing modes, `dip_lift` only from 3 spots, `pair_cancel` only with modes the pair can cancel, `respect_speaker_bass` only when `speaker_bass` is true, and `virtual_bass` only for speakers that play little low bass.

| Key | Default | Effect |
|---|---|---|
| `full_range` | `false` | Correct above 300 Hz even from 1 or 2 spots, which also lets the timing versions be offered. |
| `strong_correction` | `false` | Correct every frequency the measurement reached fully, whatever its confidence, with wider limits above 300 Hz (-8 to +3 dB). Also lifts the quick limit. |
| `ignore_mic_limits` | `false` | Trust the microphone fully from 20 Hz to 20 kHz and correct up to 20 kHz. Meant for a microphone the user knows to be flat, so clients show it as an advanced option. |
| `ringing_correction` | `true` | Cut the ringing bass modes, see [Cutting ringing bass modes](#cutting-ringing-bass-modes). |
| `dip_lift` | `false` | Lift broad dips every spot agrees on by up to 6 dB, see [Target curve](#target-curve). |
| `pair_cancel` | `false` | Let the stereo pair cancel the modes it can, see [Pair cancel](#pair-cancel). |
| `respect_speaker_bass` | `true` | Lift no bass where the speaker was seen to process its own bass. Only matters when `speaker_bass` is true. |
| `virtual_bass` | `true` when offered | Play overtones of the notes too deep for the speakers, see [Virtual bass](#virtual-bass). |

`room_correction/session/design(session_id, sound, options)` changes the design of a result. `sound` is a whole `RoomCorrectionSound` (preset, `bass_db`, `treble_db`) that replaces the result's, and is left as it is when omitted. `options` names only the options to change. The command waits until the selected version (`selected`, the version last previewed without options, `parametric` at first) is designed for the new design, switches a running preview to it and designs the other versions in the background, sending the session as each one is done: `quieter_db` holds the versions designed so far. A preview of `off` stays on `off`. A command sent while an earlier one is still designed builds on the earlier one's design and replaces it, so the earlier design never shows. Sending the current design changes nothing. The combined room is kept with the result, so a design takes no new analysis: about 0.03 to 0.2 seconds per version. Once a result exists, the presets are designed ahead for the selected version. The result's `recommended` version is `parametric`. Unknown option names in a stored result are left out. The command refuses an option name it does not know. An option value is read as a bool: `true`, `1`, `"1"`, `"true"`, `"True"`, `"on"` and `"ON"` turn the option on, and `false` and any other integer or text turn it off. Any other value, such as `1.0`, `null` or a list, makes the command leave all options as they are, also the ones sent with it. The result's `summary` follows the selected version with the current design. The result's `about_room` shows the room before and after the selected version with the current design: `freq_hz` and per channel `before_db` and `after_db`. Its `after_db` leaves out the broadband gain of the version (the headroom, the centering cut), the median of the change outside the corrected range without the shelves on top, so before and after meet outside the corrected range except where the bass and treble setting or a phone's tilt plays.

### Preview

**Preview.** `room_correction/session/preview(session_id, variant, options)` lets the player play its normal audio through a version without storing it, and with `variant` null ends the preview. The version plays in place of the player's room correction, in memory only (`set_room_correction_preview`), also while the player's DSP is switched off, and the user's own DSP filters play as they do without the preview. The session's `preview` names the version that plays, `unknown` during a blind block.

**The selected version plays by itself.** Once a result exists, the session previews `selected` on its own: on the music that resumes after measuring, on music that already plays when `profiles/edit` opens a profile, and on music that starts while the result shows and no preview plays. A source that is no queue gets it too when it really plays again. Spotify Connect usually ended its own session by then, so nothing resumes there and the preview starts once the user presses play. The edit of a profile saved as `off` previews `off` instead, so it starts with the sound of the profile, while `selected`, which is never `off`, stays the version its design shows. `session/preview` with no version ends that until the next preview command, and a player that is grouped, or whose own stream plays music in 5.1 or 7.1, gets none. Apart from that `off`, the session names as `selected` what such a preview plays: a design that finishes late, or a preview that a newer one overtook, never changes the selection.

Every preview, design change or option override reaches playback as a change of the room correction does (`follow_dsp_change`): the clients get `player_dsp_config_updated` with the unchanged DSP config and then `player_dsp_applied` with the seconds until the switch is heard. A stream with the live DSP stage hands over to the new version without a restart (see [Changing the DSP while a stream plays](../streams/README.md#changing-the-dsp-while-a-stream-plays)). A stage cancels its own delay (see [The room correction stage](#the-room-correction-stage)), so the versions line up at the exact sample: a switch between a version without delay and a timing version with its 60 ms keeps every sound at its place and the stream at its length. Ending the preview gives the player its stored room correction back the same way.

**Keeping the switches seamless.** A session holds the player's DSP live (`hold_dsp_live`) from its start and again with every command, until its result is saved, it ends, or an unsaved result closes as idle or is left without a preview by `session/preview` with no version. So the music that resumes after measuring and every stream that starts while the user works on the result get the live DSP stage, and a Sendspin session buffers about 2 s ahead instead of 30 s. Playback restarts once only for a stream that started before the hold, such as music that already played when its session began, and for every switch on a provider that builds its own stream from the DSP filters and takes no handover (AirPlay, Snapcast, universal groups, MSX).

**When a switch is heard.** A switch is heard once the audio the player holds ahead has played. No stream is paced closer to real time for a preview: about 10 s on a player that fetches its stream over HTTP, which gets a 10 s head start, about 2 s on Sendspin, and on AirPlay after the whole lead of the stream that the restart starts, about 9 s. `player_dsp_applied` tells the seconds for the player at hand. The session's `preview_switching` is true from a preview or design switch until that event has come and its seconds have passed, and the session is sent again then. There is no mark in the audio at the switch.

**Option overrides.** A preview may pass `options` that differ from the result's for that preview only, such as `{"ringing_correction": false}`. Switching to such a design and back is seamless. A preview with `options`, also `{}`, leaves `selected` alone. The session does not tell which options a preview plays with, the client that asked for them knows.

**Loudness matching.** Every version plays at the same loudness, at the same level in the preview and once saved. Loudness is the K-weighted (ITU-R BS.1770) power of the corrected response from 20 Hz to 20 kHz with equal weight per octave, as pink noise plays it, averaged over the speakers. A bass peak the correction cuts then counts about as much as listeners hear it, so `off` does not play quieter in the midrange than the corrected versions. The reference is fixed when the result is computed: the quietest version designed for the defaults. Each design gets the gain that brings it to the reference, or plays at its own level when it is quieter (the `level_match_db` of its profile). In the preview, `off` plays as loud as the selected version and follows it when the design changes. The result's `quieter_db` gives per designed version how many dB quieter it plays once saved than the player plays without room correction. That holds for `off` too, which is saved at the same level as the other versions, so switching the room correction of the player off after that is louder by as much. A design is never raised above unity gain, one that falls below the reference logs a warning. A profile keeps the reference in its `room.json` under `loudness_reference_db` so an edit plays at the same level.

**The limiter in a preview.** While the player's DSP is off, every version of a preview plays through the limiter that follows a correction (see [The room correction stage](#the-room-correction-stage)), `off` too. While the DSP is on, no version gets one. So a switch never adds or removes it. The loudness match is worked out from the responses and does not know the limiter. On audio that peaks above the limiter's ceiling of -2 dBFS behind the correction, the limiter takes more off a version that overshoots more, so a timing version can lose more of its peaks than a version that corrects the level only.

### Saving a version

`room_correction/profiles/save(session_id, variant, name, options)` stores a version of a session's result, with the result's sound setting and options (and option overrides like a preview), as a profile of the session's player under a name, and turns the player's room correction on with it. It returns the profile as a `RoomCorrectionProfile` model. Saving closes the session: it is sent once more with state `applied`, and every later command on it fails with `unknown_session`. When playback fails to follow the new profile, the profile is stored and chosen all the same and its session closes, and the command returns the error of the playback. Without a name, or with a blank one, the profile is named after its mode and day in the server's time zone, such as `Seat, 5 Mar`, with the time added (`Seat, 5 Mar, 14:30`) when the player has a profile of that name. There is no limit on the number of profiles. A profile saved from a result also holds the `sound` setting and the design `options` that were chosen.
## Changing a profile

**Changing a profile.** Next to the taps, `room.json` holds what the versions are designed from: the combined room with its IRs, the modes, the pair cancel designs and the all-passes designed so far (the engine's part, with its own `format_version`), the result without its designs, the measured speakers and the loudness reference. `room_correction/profiles/edit(profile_id)` opens it as a new session in state `result`, with the profile's sound, options and version, its mode and speakers, its `profile_id` and no recordings. While the player has a measurement result that is not saved, the edit is refused with `unsaved_result` until that result is saved or discarded, and while the player measures it is refused with `invalid_state`. An edit that is already open on the player, of this or another of its profiles, ends with `replaced` and the changes it did not save are lost, so a client asks the user before it opens another one. The session offers the same design and preview commands, its previews play on the profile's player. `profiles/save` on it changes the profile in place, keeping its name unless a new one is given, and keeps room correction on or off as it was, then the session closes with state `applied` as after any save. That also holds when playback fails to follow the change: the profile keeps it and the command returns the error of the playback. While an edit opens, which waits for its first design, only commands that start a session on the same player wait for it. Changed taps are stored under a new file name, so a stream that plays the profile takes them at once. Saving without changes writes the same taps at the same level. A `room.json` that does not read back in full refuses the edit with `not_adjustable`, as does a profile without `room.json`. A player whose own stream plays music in 5.1 or 7.1 refuses it with `multi_channel_output`, as a start does.

An edit session that gets no command for `IDLE_CLOSE_SECONDS` (30 minutes) closes with `idle_closed`, and the changes it did not save are lost: unlike the result of a measurement, it does not stay open.

An edit session keeps its previews under `room_correction/edits/<session id>/` in the cache folder, removed when the session ends and on every start. The taps of each change are stored with the profile:

| Path | Content |
|---|---|
| `profiles/<profile id>/correction_<N>.wav` | The profile's taps after the N-th change through `profiles/edit` (N is `correction.revision` in `profile.json`). The file before it stays until the next change. |
## Microphone calibration files

A measurement microphone usually comes with a calibration file. `room_correction/calibration/add` stores one: a text file with a frequency in Hz and its dB on each line, as REW, miniDSP, Sonarworks, Dayton and CSL hand them out. Lines that do not start with two numbers are skipped. Tabs, spaces, semicolons or commas separate the columns, and the numbers may have decimal commas when it is not commas. The file needs at least 10 points, rising frequencies, values within -30 to 30 dB and commas that can be read in only one way, otherwise it is refused with `invalid_calibration`, as is a file of more than `CALIBRATION_MAX_CHARS` characters. `CALIBRATION_NAME_MAX_CHARS` characters of its name are kept. `room_correction/calibration/list` returns the stored ones as `RoomCorrectionCalibration` models, newest first, and `room_correction/calibration/remove` removes one. After an add, and after a remove that removed a file, the server sends `ROOM_CORRECTION_CALIBRATIONS_UPDATED` with no object id and the same list as data. `room_correction/session/set_calibration` picks one for a session, which keeps its own copy. An id that names no stored calibration fails with `invalid_calibration` too. The calibration curve is interpolated onto the analysis grid, held flat outside the range it covers, and taken out of every spot's response.

The microphone calibration of a session can change until the first spot is recorded and not refused. A stored calibration lives in `calibrations/<calibration id>.json` with its curve.

## Kept recordings

A session started with `keep_recordings` writes what it records into its folder, as 24 bit FLAC, which then lives under `room_correction/sessions/<session id>/` in the Music Assistant storage folder. Without it no recording of the room is written to disk at all. The session tells so with `recordings_kept`. A session that ends without a saved profile keeps its folder for `UNSAVED_RECORDINGS_SECONDS` (7 days), so a measurement that went wrong can be looked into: one that is stopped, cancelled, discarded with its result, replaced from another client, failed and closed as idle, or still open when the server stops. The folder then gets an `ended.json` with the player and the time the session ended. When that cannot be written, on a full disk for example, an error is logged and a later start deletes the folder. Only the newest such folder of each player stays: one that ends deletes the older ones of its player. A session that ends before it recorded anything keeps no folder and deletes none. The 7 days are checked at start, each time such a session ends and when the next one expires, and all of a player's go when the player is removed or merged into another. An unsaved result keeps its folder while its session is open, also through its idle close, which only ends the preview. Once the result is saved, the folder stays until the last profile saved from it is deleted or the player of those profiles is removed, and those profiles tell so with `recordings_kept`. At start the server deletes every kept session folder that does not belong to a profile and has no `ended.json`, such as one of a session that was open when the server stopped without closing it, unless a profile folder could not be read (one a newer version wrote, or a damaged one) or the profiles folder could not be listed, since a profile the server did not read may own any of them. A folder that cannot be deleted, or only in part, is logged as an error and tried again each time the 7 days are checked, one without an `ended.json` that the start could not delete at the next start. The test signal file of a step (`playing.wav`) is no recording and never stays in the folder. A file that cannot be written, on a full disk for example, is logged and left out, and the measurement goes on.

**Downloading recordings.** `GET /room_correction/sessions/<session id>.zip` on the webserver returns the recordings (`.flac`) and the analysis files (`.json`) of a kept session folder as a zip, without the test signals and previews of a session that is still open (`Content-Disposition: attachment; filename="room-correction-<session id>.zip"`), written while it is sent, so without a `Content-Length`. It needs a bearer token or a Home Assistant Ingress login (401 without) of a user with the `config.players.write` scope and access to the player the recordings were made on (403 without), also after the session ended while its folder stays, and answers 404 for any session whose folder is not kept or has gone.

| Path | Content |
|---|---|
| `sessions/<session id>/result.json` | The result as first computed, as sent to clients. |
| `sessions/<session id>/schedule.flac`, `schedule.json` | The seat's test signal and its description. |
| `sessions/<session id>/check_quiet.*`, `check_level.*`, `live_level.*` | Recording (`.flac`) and analysis (`.json`) of the quiet check, level step and live level step. |
| `sessions/<session id>/pos<N>.flac`, `pos<N>.json` | Recording and analysis of spot N. An earlier attempt is kept as `pos<N>_try<K>`. |
## Blind comparison

The blind comparison is experimental: it is meant for the test phase of room correction and may change or go away, so it has no models of its own and its commands take and return plain objects. A blind block compares two sounds of a result over labelled trials: the preference trials of `BLIND_TRIALS`, with each sound labelled 1 in half of them, plus its hidden trials, never the first, in which both labels play the same sound. `room_correction/blind/start(session_id, sounds)` takes the two sounds, each `{"variant", "options"}` with the design options that differ from the result's, and never `off` (`unknown_variant`). A grouped player refuses the start with `grouped_player`, as it refuses a preview, also one that joins a group while the sounds are prepared. A start is refused with `invalid_state` while a design change is prepared, and when the user chooses a newer preview, design change or blind start before it plays. The preview that new music gets by itself refuses no start. Both sounds are designed before the first trial plays, so a block restarts playback at most once, before its first trial. A block whose first label cannot play is dropped, and its preview ends with it. The server keeps which sound a label plays: meanwhile the session's `preview` is `unknown`. `blind/play(session_id, label)` switches between the labels `"1"` and `"2"`, one switch at a time, and returns once the player told when the switch is heard (after `BLIND_HEARD_WAIT_SECONDS` at the latest). `blind/answer(session_id, answer)` takes `"1"`, `"2"` or `"same"`, and is refused with `listen_longer` until each label played `BLIND_MIN_LISTEN_SECONDS` in one stretch after its switch was heard, and while a label switch is not heard yet. Listening time passes only while the player reports that it plays and never before the switch to the label is heard, so a paused or stopped player answers no trial. The player's position is not looked at, since a change of it sends no player event. The last answer ends the block and reveals its result, as `blind/stop(session_id)` does early with the verdict `incomplete`. Either way the player then previews `selected` again, as a `session/preview` of it does. A change of the sound or the options, a preview, ending the preview, grouping the player and a 5.1 or 7.1 output drop a block, and the last two end the preview with it. Near the end of a track a player has all of its audio and no stream is open that a label switch could reach. A label switch or an answer is then refused with `between_tracks`: the block goes on, the answer does not count, and the same command works once the next track plays. A player whose stream takes no DSP change while it plays would pause the music at every label: a label switch or an answer on it is refused with `restarting_player`, and the block and its preview end. The server takes it for the end of a track only while the player still plays the queue session whose stream last took a switch, and no stream of it that started without the live DSP stage. So the block also ends when the user turns to another source that takes no switch. `blind/get` needs the `config.players.read` scope, the other blind commands `config.players.write`.

A label switch reaches playback as every preview switch does, seamless on a stream with the live DSP stage, and nothing in the audio marks it. Each sound of a block is written to two files with the same taps, and a label switch always plays a file other than the one that plays. The files of a dropped block are deleted when the preview ends or another block plays, and with the session at the latest. So the stream hands over to a new filter also when both labels play the same sound, and the player's events and the delay they tell are the same for every label switch. The block's `switching` is true, as the session's `preview_switching` is, from the switch until the player's `player_dsp_applied` has come and its seconds have passed (see [Preview](#preview)), and a label's listening time counts from then. So on a player that fetches its stream over HTTP a listener waits about 10 s after each switch before the new label plays, about 2 s on Sendspin.

Both sounds play as loud as the quieter of the two would in a preview, by the loudness match of the previews, and both are corrections, so both play through the same limiter. The limiter is not part of the match: on audio that peaks above its ceiling behind the correction it takes more off the sound that overshoots more, as it does once that sound is saved.

The block is not part of the session. `room_correction/blind/get(session_id)` returns it, null without one, and every blind command returns it too. Every change of the block or its session sends a `provider_event` with object id `room_correction/blind` and the data `{"session_id", "player_id", "blind"}`, with `blind` null once the block is dropped. A user who is limited to some players gets the blocks of the sessions of those players only, as with the session events. The block holds:

| Key | Content |
|---|---|
| `block_id` | 16 hex characters. |
| `trial_index`, `block_size` | The trial that waits for an answer, from 0, and the number of trials. |
| `playing_label` | `"1"`, `"2"` or null before a label is switched to. |
| `min_listen_s` | How long each label has to play in a trial before an answer. |
| `switching` | True from a label switch until the player plays it. |
| `can_answer` | True while `blind/answer` takes an answer. The block is sent when it turns true. |
| `done` | True once every trial is answered. |
| `result` | Null until the block ends, then `sounds` (`variant` and `options` of each), `picks` per sound, `same`, `identical` (`trials` and `same`), `p` (the two-sided binomial p of the picks, since either sound could have been the preferred one), `verdict` (`prefers`, `no_preference` or `incomplete`), `preferred` (the index of the preferred sound or null) and `trials` (each `kind`, `sounds` and `answer`). |

## Limits

- **Dips.** Boosts stay small (+3 dB in the bass, +2 dB above, +6 dB for a broad dip with `dip_lift`) while cuts may go deep (-12 dB in the bass), so a dip is only partly filled.
- **Below the speaker's roll-off.** The range stops where the response stays 6 dB down for an octave, and nothing below it is corrected.
- **High frequencies from a phone.** A phone microphone is trusted only up to about 4 kHz and not corrected above 8 kHz, and above 1 kHz only what is narrower than about an octave is corrected, unless a calibration file or `ignore_mic_limits` says otherwise.
- **Few spots.** With fewer than 3 spots the correction stays below 300 Hz, since the spread cannot tell a seat-specific peak from a room mode.
- **Timing away from the seat.** The timing versions correct timing for the seat they were designed at, so a room session never offers them.
- **Ringing and reflections.** The mode cuts aim for a 0.2 second decay, only at modes that ring alike at every spot, and reflections are not corrected at all.
- **Level-dependent chains.** A speaker or phone that changes its tone with level is only measured right at the test level (`level_dependent`).
- **Peaks over full scale.** A correction can push audio at full scale over full scale, more so with the timing corrected, and the limiter behind it takes those peaks off while the player's DSP is off. With the DSP on, that is left to the user's own filters.

## Code map

`music_assistant/controllers/room_correction/`:

- `controller.py`: the `RoomCorrectionController` core controller: API commands, routes and what it stores.
- `profiles.py`: the profile store, kept in memory so a stream never waits on the disk.
- `session.py`: the session class, made of the layers below.
- `session_base.py`: what every session is: its player, its state, its capture client and its events.
- `capture.py`: the capture WebSocket, the ring buffer and the clock mapping.
- `constants.py`: file names, limits, states and error codes.
- `player_control.py`: what a session does with its player: test signals, volume, power, mute and the music.
- `measuring.py`: the measuring steps: phone check, live level, spots, analysis and progress.
- `engine.py`: the bridge from the session to the helpers in `music_assistant/helpers/room_correction/`.
- `audio_utils.py`: filter responses, taps, loudness and audio files.
- `result.py`: the result of a session: design, preview, level match and what a profile is saved from.
- `blind_session.py`: the blind block of a result: its label switches, answers and events.
- `blind.py`: the trials and the verdict of a blind block.
