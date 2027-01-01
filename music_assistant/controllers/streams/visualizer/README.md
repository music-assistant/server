# Visualizer Data

The one source of visualizer data in Music Assistant: what a player plays, as the waveform, spectrum, loudness, onsets, beats and colors that a visualizer draws. It runs per player, and only while someone watches that player.

It reads the decoded audio that the streams controller buffers for playback (see [AudioBuffer](../README.md#audiobuffer)). So any player can be watched, whatever protocol it plays over, and watching never changes what it plays. A live source (Spotify Connect, AirPlay Receiver, line-in) and Dolby Atmos passthrough have no such buffer, so there is nothing to draw for those.

What goes out is made for drawing, not for listening: 8 bit mono, about 5 seconds before the player plays it.

## Parts

```
visualizer/
  messages.py  - What a visualizer can ask for (VisualizerType) and the four messages it gets
  tap.py       - VisualizerSource: subscriptions, and one Tap per watched player that reads its audio and makes the frames
  features.py  - Spectrum, loudness and onsets, computed by aiosendspin
  relay.py     - VisualizerRelay: the WebSocket for apps and browsers
```

`mass.streams.visualizer` is the source, and `subscribe()` is the only way out of it. A provider in the server calls it, and the relay calls it for every viewer that connects. All who watch a player share its tap: the first one starts it, the last one that leaves stops it.

```python
unsubscribe = self.mass.streams.visualizer.subscribe(
    player_id, {VisualizerType.SPECTRUM, VisualizerType.BEAT}, self._on_visualizer
)
```

The callback gets a `VisualizerFrame`, a `VisualizerReset`, the `VisualizerColors` or a `VisualizerTrack`. These are the messages of the [wire format](#wire-format) below: `data` of a frame is its payload, a reset is `stream/clear` or `stream/end`.

The numbers and values of the types are those of the visualizer role of Sendspin, with the waveform and the track added, so a client can draw both with the same code. That role itself only has the audio of players that play over Sendspin. Spectrum, loudness and onsets are computed by `aiosendspin`, which comes with the Sendspin provider: a server without it offers waveform, beats, colors and the track only.

## From a Position to the Clock

A frame carries the moment its audio is heard, on the server's clock (`time.monotonic()`), so a viewer draws it at that moment whatever the network did.

A tap reads in media time: chunk N of the buffer is second N of a track. The position in the track tells at which moment second zero was heard, or would have been, and from that anchor every moment in the track follows, at the speed it is played.

A radio station has no second zero. A player that asks for a station joins its buffer where it is, and counts its position from there. So for a live stream the position counts from the chunk the last playback reader started at (`AudioBuffer.reader_start`).

The position comes from two places. The queue has one right away, but it counts from the moment the player was asked to play, and a player can take seconds before it sounds. The player itself knows better (`reported_position()` of the queue controller), but only tells after a while, and some never do. So a timeline starts from the position of the queue, and moves along when the player turns out to be elsewhere:

- The first report of a player counts in full.
- A later one moves the timeline only as far as it proves it wrong. A player that counts in whole seconds can be anywhere in the one it reports. And a report that was on its way for a while makes a player look late, so the first quarter of a second of that is ignored.

A timeline that moves keeps its frames: they go out again with their new moments, after a `stream/clear`. It can move up to 3 seconds later. Its frames are that much further ahead then, and what seemed to be heard already is still to come. That is why a tap keeps the last seconds it made, and why it starts reading 3 seconds before the position of the queue when the player did not report one yet.

Another track, a seek of more than 3 seconds, a resume, another speed or a player that joins a station again starts a new timeline: every frame of the one before is dropped, here and by the viewers.

How well a frame matches the sound depends on how precisely the player reports its position. For one that counts in whole seconds it can be off by half a second.

## Why Frames Are Made Late

Reading and computing are apart:

- **Read as soon as it is there.** Players fetch in gulps and the buffer lets go of played audio. A radio station keeps only the last seconds it handed out. So a tap waits for each second and reads it right away, as mono 16 bit at no more than 48 kHz. It holds at most 120 seconds, about 11 MB.
- **Computed when it is due.** A second becomes frames once all of it is within 5 seconds of being heard: one second per pass, in a thread, as this takes long enough on a slow machine to be heard in playback. A seek throws no work away, and no viewer gets the audio faster than it is played.

Beats are the exception. They come from the Smart Fades analysis and go out for the whole rest of the track at once, as soon as [that is there](#looking-ahead).

Someone who joins while something plays gets the frames that are still ahead right away. Spectrum, loudness and onsets are only computed while someone asks for them, so whoever is the first to do so on a player that is watched already gets those up to 5 seconds later.

## Looking Ahead

Five seconds is too short to build up to something. So a visualizer can ask for the `track` as well: its length, tempo and key, and how the energy, the bass and the vocals go over the whole of it. Then it sees a drop coming, and where the singing starts. Nothing is computed for it: this is what Smart Fades keeps of a track for its crossfades.

Every new timeline starts with one, so what a visualizer knew of the last track ends there. Without an analysis it holds the length only, and another one follows when the analysis is ready. Of a live stream nothing is known.

Smart Fades analyzes a track while it plays for the first time, and needs all of its audio for it. A tap looks for that analysis as long as the track plays:

- Most sources hand out their audio in a few seconds. A track that does not fit in the playback buffer takes longer, until enough of it has played.
- A source that hands it out at playing speed (`StreamDetails.is_realtime`) has all of it at the end of the track only, so there it counts from the second play on.
- A track in which Smart Fades finds no beat never gets an analysis, and neither does one over half an hour, an audiobook or a podcast.

## One Level for Every Track

The buffer holds a track as it was mastered, and a quiet master is easily 10 dB below a loud one: a sixth of the height of the spectrum. So every item is brought to the same loudness before it is drawn (`DRAWING_LOUDNESS`), and a visualizer needs no automatic level of its own for that.

How loud an item is comes from `StreamsAudio.get_source_loudness()`: what was measured of it or what its provider tells, and while there is none the estimate that volume normalization plays it on. When nobody knows, it is drawn as it is. So is the audio of a source that sets the level itself, such as Spotify with its own normalization on. When more gets known while an item plays, the level goes there by 1 dB a second. Peaks that no longer fit are cut off.

The level is not the target the user listens at. That one is lower, and would leave part of the 8 bits of the waveform unused. At -9 LUFS, a common modern master stays as it is.

## Wire Format

The reference for apps that draw. The WebSocket is `/visualizer` on the webserver (the port of the app and the API). Over remote access it is the data channel `visualizer`, or `ws:visualizer:<unique id>` for more than one at a time. The MilkDrop provider serves the same under the address `/milkdrop_visualizer` (channel `milkdrop_visualizer`) while it is loaded.

A server has it from `API_SCHEMA_VERSION` 150 on. A client that is not bundled with the server checks the `schema_version` of `server_info` first.

### Sign-in

The first message is `{"type": "auth", "token": "..."}`, answered with `{"type": "auth_ok"}`. A connection through Home Assistant Ingress is signed in already: it sends no auth message and gets no `auth_ok`. A client that is refused is closed with code 4001 and the reason.

A user needs the scope `players.read`, and can watch the players they may use. Any other player is answered like one that does not exist. The server closes the connection when that access changes. A client connects again, and signs in with the access the user has by then.

What to watch is on the URL (`?player=<player id>&types=waveform,beat`) or in the auth message (`"player": "<player id>"`, `"types": ["waveform", "beat"]`). The URL wins. Both are optional:

- without `types` a viewer gets `waveform`, `beat` and `color`; an unknown type is ignored
- without `player` it gets the first player that is playing

### Text Messages

From the server:

| Message | Meaning |
|---|---|
| `{"type": "stream/start", "payload": {"visualizer": {"types": [...], "rate_max": 30, "spectrum": {"n_disp_bins": 64, "scale": "mel", "f_min": 40, "f_max": 16000}}}}` | Once, after the sign-in. `types` is what this viewer gets: what it asked for, without what this server can not make. `rate_max` is there with spectrum or loudness, `spectrum` with spectrum. |
| `{"type": "stream/clear", "payload": {"sample_rate": 44100}}` | A new timeline. Drop every frame received before it. `sample_rate` is that of the waveform from here on. Also sent to a viewer that joins while something plays, before its first frames, and when the sound turns out to come earlier or later than the frames said. Those that still count then come again, with their new moments. |
| `{"type": "stream/end"}` | Nothing plays any more. Drop every frame received before it. |
| `{"type": "color", "payload": {"primary": [r, g, b], "accent": null, ...}}` | The palette of the artwork, on every change. A field without a color is `null`. The fields: `background_dark`, `background_light`, `primary`, `accent`, `on_dark`, `on_light`. |
| `{"type": "track", "payload": {"start_us": ..., "duration": 215.3, "bpm": 128.0, "beats_per_bar": 4, "key": "F#", "mode": "minor", "energy": [0, 12, ...], "bass": [...], "vocals": [...]}}` | What is known of the whole track, to [look ahead](#looking-ahead) with. It follows every `stream/clear`, comes again when more is known, and takes the place of the one before. `start_us` is the moment the start of the track is heard, or would have been, on the server's clock. `duration` is how long it takes, in seconds. The curves run over the whole track in 1800 steps of equal length, with a value from 0 to 255 for each: `energy` is how loud the music is, 255 at its loudest, `bass` how loud the part below 120 Hz is on the same scale, and `vocals` how likely it is that there are vocals. What is not known is `null`. |
| `{"type": "server/time", "payload": {"client_transmitted": ..., "server_received": ..., "server_transmitted": ...}}` | The answer to `client/time`, with the server's clock in microseconds. |
| `{"type": "error", "message": "..."}` | There is no such player. The connection closes after it. |

From the viewer:

| Message | Meaning |
|---|---|
| `{"type": "client/time", "payload": {"client_transmitted": ...}}` | Asks for the server's clock, to turn the timestamps of frames into the viewer's own time. `client_transmitted` comes back as it was sent. |
| `{"type": "client/goodbye"}` | The viewer leaves. |

### Binary Messages

`[type: 1 byte][timestamp: int64 big endian, microseconds][payload]`

| Type | Number | Payload |
|---|---|---|
| loudness | 16 | uint16 big endian, K-weighted: 0 is -60 dB or less, 65535 is 0 dB. |
| beat | 17 | 1 byte of flags: bit 0 is a downbeat. |
| spectrum | 19 | 64 x uint16 big endian, the level of each band from low to high, on the scale of loudness. |
| peak | 20 | uint8, the strength of an onset (1 to 255). Only sent when there is one. |
| waveform | 22 | 1024 mono samples as uint8, 128 is zero. The windows follow each other without a gap or an overlap, and the timestamp is the end of the window. |

The levels are those the audio is [drawn at](#one-level-for-every-track), not those of the file or of what the player plays. Spectrum and loudness come 30 times a second of audio. Frames of one type come in the order they are heard, which does not hold between types.
