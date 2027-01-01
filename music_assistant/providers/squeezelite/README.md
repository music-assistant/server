# Squeezelite provider

Plays to slimproto players: Squeezelite, squeezelite-esp32 and the Logitech hardware.
`player.py` plays the queue of a player that plays alone. A player in a Sendspin group is
played by a bridge, and this file is about that bridge.

## The Sendspin bridge

The bridge is a client in the Sendspin group. It takes the PCM of the group and sends it to
the player as one HTTP stream, whose frames are due at instants of the Sendspin timeline.

| File | What it holds |
|---|---|
| `sendspin_bridge.py` | The bridge of a player, the session of one stream and the manager of all bridges |
| `bridge_sync.py` | The clock of the player and the loop that keeps its stream on the timeline |
| `bridge_role.py` | The Sendspin role of the bridge client |
| `bridge_flac.py`, `bridge_mp3.py` | The encoders. They hold no timeline: PCM goes in, frames come out |

## What a player is sent

The Playback quality setting of the player decides, together with the codecs the player says it
plays:

| Playback quality | The player plays the codec | It does not |
|---|---|---|
| High quality, compressed | MP3, 320 kbit/s | PCM, 16 bit |
| Lossless, compressed | FLAC | PCM |
| Lossless, uncompressed | PCM | |

A stream that fails is restarted in the format it had. The bridge never picks another format by
itself: the setting is what the user asked for. When a player does not keep up, its troubleshooter
offers a lower quality.

The bridge lists the formats of the player to Sendspin at the time they are asked for. MP3 stops
at 48 kHz, so for a player that is sent MP3 only the sample rates up to that are listed and
Sendspin resamples the rest. A player that has none of the sample rates of MP3 gets PCM. A new
setting takes effect with the restart of the playback that follows it.

## MP3 on a timeline

An MP3 encoder and decoder together delay the audio by 1105 frames. The stream opens with an info
frame that names the delay of the encoder, which players read to leave out exactly that much, so
frame `n` of the PCM is frame `n` of what is played. A player that does not know the info frame
plays that delay and the frame itself, 47 to 71 ms, and its clock does not show it.

The bit reservoir is off: every frame holds its own audio. The encoder then waits with little, and
what a player can not decode yet (`frames_held`) can be told from the number of frames alone.

The stream opens with silence, which the player buffers before it reports that it is ready. It
holds back 4 KB of a stream undecoded, a tenth of a second at 320 kbit/s, so there is silence for
that on top of what it needs to start: nearly half a second in all, which also is more than the
bytes it waits for.

MP3 is encoded in a thread, as a block of it takes long enough to hold up the event loop. The
writer of a stream waits for each block before it takes the next one, which keeps them in order,
and at the end of the stream there is no more than the one block to wait for.
