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
