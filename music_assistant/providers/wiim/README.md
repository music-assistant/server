# WiiM / LinkPlay Player Provider

## Overview

The WiiM provider discovers and controls speakers built on the LinkPlay platform: WiiM and Audio Pro
speakers, and other LinkPlay devices such as Edifier. One provider instance handles two kinds of
device with very different abilities. It also runs the native LinkPlay multiroom grouping (leader
and followers) of both kinds, and treats a stereo pair made in the WiiM Home app as one
multi-channel player.

The provider depends on two libraries (see `manifest.json`):
- `wiim`: the official WiiM SDK. It drives WiiM and Audio Pro speakers over UPnP and the LinkPlay
  HTTP API, with UPnP event subscriptions.
- `pywiim`: a low-level LinkPlay HTTP client. It drives the generic devices, and reads and changes
  the multiroom topology of both kinds.

## File Structure

```
wiim/
├── __init__.py          Provider entry point, declares SYNC_PLAYERS
├── provider.py          Discovery, routing a device to its backend, address changes
├── player.py            WiimPlayer: an official WiiM / Audio Pro speaker over the SDK
├── sources.py           Resolves the active source: inputs, our own stream, external sessions
├── linkplay_player.py   LinkPlayPlayer: control protocol of a generic LinkPlay device
├── grouping.py          NativeGroupCoordinator: native multiroom topology of both backends
├── helpers.py           Device classification, slave-list uuid mapping, set channels
├── constants.py         Id prefix, backend markers, input, passive and external sources
├── manifest.json        mDNS type, requirements
└── strings.json         Translated grouping error
```

## Two Kinds of Device

Discovery reads the UPnP description of a device and picks its backend (`is_official_device`):
- **Official** (`WiimPlayer`, backend `official`): a manufacturer of Audio Pro, or the Linkplay
  manufacturer with a WiiM model name. Generic LinkPlay OEM devices report the same Linkplay
  manufacturer, so the model name tells them apart.
- **Generic** (`LinkPlayPlayer`, backend `generic`): every other device that answers the LinkPlay
  HTTP API. A device that does not answer it is not added.

| | Official (`WiimPlayer`) | Generic (`LinkPlayPlayer`) |
|---|---|---|
| Protocol role | native | control |
| Playback | its own, through the SDK | none: DLNA or AirPlay of the same device plays |
| Volume and mute | yes | yes |
| Inputs and source selection | yes | no |
| Native grouping | yes | yes, while its LinkPlay API is reachable |
| State updates | UPnP events and a poll | a poll |

The generic protocol has no audio path. It brings the device identity, volume and mute, and native
grouping. Playback, transport state and current media come from the audio protocols the player
controller attaches to the same player. It points the automatic output choice at DLNA
(`default_output_protocol_domain`).

Both kinds report the device's UUID, IP address and MAC address (when mDNS gives one) as
identifiers. The player controller uses them to attach the other protocols of the same device
(AirPlay, DLNA, Squeezelite and others) to its player. Protocol ids are `wiim_` plus the UPnP UDN,
so they never collide with the DLNA provider, which uses the raw UDN.

## Discovery and Player Lifecycle

Devices come from mDNS (`_linkplay._tcp.local.`) and from the manually configured IP addresses.
An mDNS event is debounced for 5 seconds per address. A device whose mDNS record carries a
`uuid` that is already attached only gets its address checked. mDNS removals are ignored; the
availability checks below notice a device that is gone.

To read the identity, the provider probes `description.xml` at the advertised port, at 49152 and
59152, and at port 80, and uses the first that answers. Nothing is contacted for a player the user
disabled (`wants_protocol`).

A speaker that follows a leader whose slave list was not read yet is looked at again after 30
seconds. Only that slave list tells whether the speaker belongs to the leader's stereo pair (see
[Stereo Pairs](#stereo-pairs)); a speaker of a pair gets no player.

When a known device shows up at another address, the provider first checks that the address still
hosts the same UDN. A generic player builds a new HTTP client against the new address and keeps the
old one when the new address does not answer. An official player takes the new location for its
next setup attempt.

**Official speaker.** The SDK device is set up in the background at every attach. While the speaker
is not reachable, setup is retried with a delay that starts at 30 seconds and doubles up to 10
minutes; a new address from discovery is tried at once. The player is unavailable until setup
succeeds. The SDK then pushes UPnP events (AVTransport, RenderingControl, PlayQueue and
availability) and checks availability every 60 seconds by itself. The player also polls every 5
seconds while playing and every 30 seconds otherwise: position, transport status and play mode,
and the slave list at most once a minute. A device the SDK marks unavailable is not asked for its
status. A detach cancels a setup that is still running and releases the SDK device.

**Generic device.** It is polled every 30 seconds: reachability of the LinkPlay API, volume and
mute, and the live group topology. While the API does not answer, the protocol reports itself
unavailable. Volume and mute are also read on demand (`refresh_volume`) just before an AirPlay
session starts at the device's own level, so a level changed on the speaker since the last poll is
not lost. The AirPlay provider waits up to one second for that read and otherwise keeps the polled
level.

## Playback

Only official speakers play. They support the player queue (`ENQUEUE`): the current item goes out
with `play_media`, and the next one is handed over in advance with UPnP `SetNextAVTransportURI`,
for gapless playback. The device gets the stream URL from `resolve_stream_url` with DIDL-Lite
metadata. That metadata says whether the URL is served as a file, which a device can ask for in
parts.

The speaker fetches files (`FETCHES_FILES`): it pauses, resumes and seeks by asking for a part of
the track. It also seeks in a file by itself (`can_seek_in_file`), so a seek in such an item goes
to the device instead of starting a new stream. When it asks for its file again after a seek of its
own, the position is read back after one second, as the device sends no event for that seek.

Pause, resume and stop go to the device through the SDK, and the position is read back after pause
and resume. While the device loads a stream of our queue it refuses a pause but takes a stop, so the
player reports `stops_on_pause` for that time and the player controller stops it instead. A pause the
device refuses raises, so the queue keeps showing what the device does. Next and previous go to the device only for a session it plays by itself, such as
Spotify Connect; the queue controller skips in a Music Assistant queue. The default playback
quality is lossless uncompressed, with sample rates up to 192 kHz and 24 bit. There is no native
announcement support; the player controller's default announcement path is used.

Volume and mute go to the device on both kinds. The firmware lifts the mute on any volume command,
so a level set while muted is held and sent just before the unmute. A device unmuted on its own
drops the held level and reports the level it plays at. On a generic device, volume and mute
commands and volume and mute reads take turns on one lock: a read started during a command waits for
it, and a command given during a read is sent after it.

## Active Source

An official speaker reports one active source from its play mode, the URI it plays and the vendor
of the app behind a session the device runs itself:
- a physical input (Line In, Optical In, TV, Phono In, Aux In) or Bluetooth: the id of that input
  (`INPUT_MODE_SOURCES`);
- Network mode with URI `wiimu_airplay`: `airplay`;
- Network mode with a `spotify:` URI: `spotify`;
- the stream Music Assistant handed the device (`_ma_stream_uri`), or any URI on the Music
  Assistant host: the queue id;
- anything else the device plays: the service of its vendor (`tidal`, `qobuz`, `amazon`, `deezer`,
  `youtube`, `soundcloud`), because a session started in the vendor app (Tidal Connect, Qobuz) or
  pushed over DLNA reports no URI at all and only names its vendor;
- a stream on the device's Squeezelite client (URI `SQUEEZELITE` as it starts, then vendor
  `squeezelite` and no URI): `squeezelite`, the protocol it plays on, as for AirPlay. Music
  Assistant streams there over its Squeezelite output or Sendspin over Squeezelite; a sync group
  reads its leader's own report, where `external` would count as a takeover and stop the group;
- any other playback: `external`, or the service whose host the stream URL is on;
- nothing loaded (no URI, or the device's placeholder `unknown`) and no vendor: the queue id while
  the queue has an item, else `unknown`.

`sources.py` holds that resolution as a pure function. The play mode and the URI come from the SDK;
the vendor and the track of an external session come from the player status the SDK polls
(`getPlayerStatusEx`), which the library maps only in part, so the provider reads them from the
status the SDK keeps and logs once when that is gone.

The vendor only names a session of another app while the session on the device is not ours. Ours
starts with the handover and ends when the device reports stopped or loads a stream that is not
ours. Until then the vendor is ignored:
- while the stream Music Assistant handed over has not been reported playing (`_ma_stream_uri`):
  a polled status lags the device by up to a poll interval, so its vendor still names the session
  the device played before;
- while it equals the vendor the device named while it played our stream (`_ma_session_vendor`):
  the device keeps naming a vendor for our stream too (Music Assistant playing Tidal reports Tidal),
  so a moment without a URI is not a takeover. A different vendor is: an app took the device over.

The source list holds the inputs the device supports plus the external services, AirPlay, Spotify
and Unknown, but never Network, the input Music Assistant's own stream arrives on. The current media
comes from the SDK's metadata, with the source name as title when it has none. For Music
Assistant's own stream the metadata `play_media` set stays until the SDK reports its own; for an
external session the title, artist and album come from the polled status, which reports them hex
encoded.

The player sets `_attr_trusts_reported_source`. The player state normally keeps the remembered
Music Assistant source and only counts a reported source as a takeover when it is in
`EXTERNAL_SOURCES`. With the flag set, any source on the player's own source list also counts as a
takeover. That adds the inputs `optical`, `hdmi`, `phono_in` and `aux_in`, the services and
`external`; `bluetooth`, `line_in`, `airplay`, `spotify` and `unknown` already count. So a switch
to TV over HDMI ARC, or a Tidal Connect session started in the Tidal app, ends the Music
Assistant source at once. A live audio source Music Assistant plays on the player, an app playing
on one of its audio protocols, and a group or sync leader still decide the active source first.
While an audio protocol is the active output, the device's own report is overruled.

A session without a URI is one an app runs on the device, such as a Cast session. Once it stopped,
the device's events report it as `paused` while its polled status says stopped. A pause that an
event reports for such a session therefore starts a poll at once, which corrects the state.

The device reports a source the app released as plain `paused`, the same as a real pause. The
player therefore sets `_attr_external_pause_idle_timeout`: an external source that stays paused
for 60 seconds counts as ended.

## Native Multiroom Grouping

`NativeGroupCoordinator` is the single owner of the native topology for both backends: which
player leads, follows or stands alone, and who belongs to which group. It builds that topology from
the slave lists leaders report over the LinkPlay HTTP API, and matches each slave to a registered
player by UDN (`match_slave_uuid_to_player_id`). A device that was discovered late is therefore
placed on the next reconcile. The SDK and the audio protocols stay in charge of playback and
state.

The coordinator reads a device's group state at once after a grouping command, a RenderingControl
event that mentions a slave, a device's setup or the move of a generic device, and at every generic
poll. The official poll reads it at most once a minute. A failed read keeps the previous topology.

Mapping onto Music Assistant's sync model:
- A leader publishes its members, leader first. An official follower publishes only its volume
  and mute, clears its playback and drops its active output. A generic follower loses its active
  output in the player controller once its control protocol reports a leader. Either way the
  player shows the leader's playback.
- A follower whose leader Music Assistant has not discovered has all grouping withdrawn
  (`grouping_locked`). It is part of a group that cannot be cleanly detached.
- A generic device that is in a native group while its LinkPlay API is down is locked the same
  way: leaving its native group first is impossible, so it must not join a second group over an
  audio protocol. A standalone generic device without its API only loses native grouping.

`set_members` on either kind goes through the coordinator. It serializes all grouping commands,
reads the live topology of the leader and of every addition first, and validates the whole batch
before any speaker joins or leaves. Two official speakers group through the SDK. Every other pair
joins over the LinkPlay HTTP API, and a cross-backend follower is removed by a kick from the leader.
A generic or mixed join needs both devices on the same router-based multiroom generation; legacy
Wi-Fi Direct devices are refused. Every change is then checked against the leader's own slave list,
for up to 10 seconds, because a device accepts a command before its role has changed. A command
that did not take effect raises.

Native grouping and audio-protocol grouping can both be possible for one device. A generic device
sets `prefer_native_grouping` while its API is reachable, so it groups natively before its DLNA or
AirPlay output does. A group that plays, or is about to play, over an audio protocol that groups
members, such as AirPlay, takes it on that protocol instead: a LinkPlay follower stops advertising
its AirPlay receiver, so a native follower could not stay in that session once its leader leaves. A
group on DLNA, which does not group, or that needs no audio protocol takes it natively. An official
speaker does not set it, so the player controller picks the grouping method by its usual order (see
the [Player Controller README](../../controllers/players/README.md)).
`is_native_group_compatible` limits native grouping to the peers `can_group_with` offers.

### Stereo Pairs

A stereo pair made in the WiiM Home app (a native set) is one player: the leader's. Its leader
reports the set channel of each set speaker while the pair plays alone, and the left or right
channel while the pair is part of a larger group. The coordinator keeps the set per leader in the
persistent cache, so it is still known after a restart while the pair is grouped, and while the
leader is offline or disabled. The set is forgotten when the player of its leader is removed for
good (`on_protocol_removed`), and at the provider start when its leader has no stored config; its
other speakers can then get a player of their own. The leader of a known set
reports the set's channel layout (stereo for a pair) and the multi-channel player type. The player
of a set speaker is removed (`remove_absorbed_players`), and discovery looks again for a speaker
that left the set. Set speakers are no group members and no grouping candidates. A pair can only
lead a group: adding it to another speaker is refused with a translated error, because the join
would take it apart.

## Device Behaviours Worked Around

- **False start.** The device can report `PLAYING` in Network mode before any URI is loaded. That
  report is ignored, so the state does not flicker. An input plays without a URI and is not
  affected, and neither is a session the device runs itself: when the polled status names the
  vendor of another app (see Active Source), the report is taken, because core ignores the source
  of an idle player.
- **Stopped input.** A device that stops on an input (Line In, Optical In) stays on it, and
  switching to that same input again does not start it. Selecting the input the device is already
  on therefore also sends a play. Bluetooth is left out, because a play there can start the phone.
- **Stale position on a new stream.** Right after a handover the device can report the new stream at
  its end, or at the position the previous content was at. A position is only taken once it fits
  the time since the handover, with 2 seconds of slack, for at most 10 seconds. The same goes for
  the enqueued stream: the event that names it brings no position, so its position starts at 0 then.
- **File loaded past its start.** The firmware loads a new file where an earlier seek on the device
  went, and drops it when that is past the end. It does this once, so the file is handed over a
  second time when its first position read is too far in.
- **Restart on the first follower.** The firmware restarts the leader's stream when its first
  follower joins. If that restart shows within 2 seconds, the queue item plays again from the
  position it had reached, as a new stream. Live streams without a duration are left alone.
- **Exact volume level.** The generic backend sends the raw `setPlayerCmd:vol` command, because the
  `pywiim` helper truncates the level it takes.
- **Unreliable group read.** The group info call can report a leader as solo when its slave list
  read fails, or give a leader without slave uuids. A leader's members are therefore taken from
  `getSlaveList`.
- **Stale reads.** A follower that moved can still be in its old leader's last list. The most
  recently read leader owns it, ranked by when the read started, so one player never shows in two
  groups.

## Testing

`tests/providers/wiim` runs without network access. The SDK device, the SDK controller and the
`pywiim` clients are `MagicMock`/`AsyncMock` objects with the attributes and calls the code reads.
`test_player.py` covers the official player: state and source mapping, input takeover, volume, the
position guards, the second file handover and the join restart. `test_grouping.py` drives the
coordinator over mocked players of both backends, `test_linkplay.py` the generic protocol and
device classification, and `test_multi_channel.py` stereo pairs. `test_lifecycle.py` and
`test_linkplay_control.py` run a speaker on a real server with fake providers (the scenario
harness): setup retries and detach for an official speaker, outputs, native followers and volume
for a generic device with a fake DLNA renderer.

Nothing runs against real firmware, so the device behaviours above are only covered as the tests
model them.

## Related Documentation

- [Player Controller README](../../controllers/players/README.md): protocol roles, identifier
  matching, grouping and the derived player state.
- [Player support: WiiM](https://music-assistant.io/player-support/wiim/)
