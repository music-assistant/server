# Player Controller Scenarios

What a user, a provider and a client can rely on from the player controller, written out as
scenarios. Each scenario is proven by the tests it names: they run a real server with stand-in
providers and devices, and check what a client sees (the player list, a player's fields, the
announcements of a player added or removed, an error).

## Reading an entry

Each entry has an id, the rule in one line, the journey in a few sentences, and two lines:

- **End-to-end** says whether the scenario suits a run against real provider code and virtual or
  real devices:
  - **yes**: as it stands;
  - **possible with**: once the run has what the line names;
  - **no**: with the reason.
- **Proven by** names the tests, as `file::test` within
  [tests/scenarios](../../../tests/scenarios), or with their full path when they live elsewhere.

An entry that covers several cases of one rule tells the journey once and lists the cases in a
table.

"The lab" in the end-to-end lines is the end-to-end test lab, music-assistant/end-to-end-test-lab.

The devices and rooms in the examples are made up: Kitchen, Office, Den, Living, Patio, and so on.

## Adding a scenario

A new test in `tests/scenarios` goes into exactly one entry: into the entry whose rule it proves,
or into a new entry with the prefix of its chapter and the next free number of that prefix. An id
is never renumbered or reused, so others can refer to it. A test checks that this document names
every scenario test once and that every test it names exists.

## Chapters

- [A device appears](#a-device-appears) (APPEAR)
- [A device goes away and comes back](#a-device-goes-away-and-comes-back) (AWAY)
- [A speaker on a smart plug](#a-speaker-on-a-smart-plug) (AWAY)
- [Several devices on one host](#several-devices-on-one-host) (HOST)
- [Zones of one chassis](#zones-of-one-chassis) (ZONE)
- [A speaker and its Home Assistant media player](#a-speaker-and-its-home-assistant-media-player) (TWIN)
- [A device that changes how it is identified](#a-device-that-changes-how-it-is-identified) (IDENT)
- [Duplicates, merging and taking a protocol off](#duplicates-merging-and-taking-a-protocol-off) (MERGE)
- [Restart and upgrade](#restart-and-upgrade) (RESTART)
- [Removing and disabling](#removing-and-disabling) (REMOVE)
- [Speakers of a set](#speakers-of-a-set) (SET)
- [Browser and app players](#browser-and-app-players) (WEB)
- [Commands to a busy player](#commands-to-a-busy-player) (BUSY)
- [What a stopped player keeps for a moment](#what-a-stopped-player-keeps-for-a-moment) (KEEP)
- [Grouping speakers](#grouping-speakers) (GROUP)
- [Sync groups and their leaders](#sync-groups-and-their-leaders) (GROUP)
- [Members of a universal group](#members-of-a-universal-group) (GROUP)
- [A group that switches its members on](#a-group-that-switches-its-members-on) (GROUP)
- [Announcements to a group](#announcements-to-a-group) (GROUP)
- [Multi-channel players in a group](#multi-channel-players-in-a-group) (GROUP)
- [A 5.1 or 7.1 stream and the members of its player](#a-51-or-71-stream-and-the-members-of-its-player) (GROUP)
- [Where playback goes](#where-playback-goes) (OUTPUT)
- [Volume](#volume) (VOLUME)
- [A pause, a stop and the end of a queue](#a-pause-a-stop-and-the-end-of-a-queue) (PAUSE)
- [A pause on a player that can not pause](#a-pause-on-a-player-that-can-not-pause) (PAUSE)
- [A live source that pauses](#a-live-source-that-pauses) (SOURCE)
- [A player's own queue as its source](#a-players-own-queue-as-its-source) (SOURCE)
- [Moving music to another player](#moving-music-to-another-player) (MOVE)
- [Songs of a Music Quiz](#songs-of-a-music-quiz) (QUIZ)

## A device appears

A provider finds a device it has not seen before. A device is one player, whichever of its
protocols are found first: the protocols of one device are tied together by what they report
about it, such as its MAC address.

### APPEAR-1 · A device found by its own provider is an available player with a queue

The Sonos provider finds the Kitchen speaker. Clients see one new player, Kitchen: available,
its power state unknown, with Sonos named as its provider and as its only output. Clients are
told about the player and then about its queue.

- End-to-end: **yes**. A virtual Squeezelite player starts.
- Proven by: `test_attach_detach.py::test_native_device_attaches_as_available_player`

### APPEAR-2 · The AirPlay and Cast receivers of one device are one player

The AirPlay provider finds the receiver of the Den device, then the Chromecast provider finds its
Cast receiver. Both report the MAC address of the device, so the Cast receiver joins the player
the AirPlay receiver got: one player, Den, with AirPlay and Chromecast as outputs and AirPlay
named as its provider. Clients are told about one new player only.

- End-to-end: **possible with** one host that runs two receivers of different kinds, such as
  AirPlay and DLNA.
- Proven by: `test_attach_detach.py::test_airplay_and_cast_of_one_device_become_one_player`

### APPEAR-3 · A player of an AirPlay receiver alone names the AirPlay provider

The AirPlay provider finds a receiver that has no other protocol. Its player names AirPlay as its
provider.

- End-to-end: **yes**. A shairport-sync receiver starts.
- Proven by: `test_identity.py::test_protocol_only_player_names_the_provider_of_its_protocol`

### APPEAR-4 · A device that is disabled by default is no player until the user enables it

A provider finds a device that it keeps disabled by default (tested for an AirPlay receiver and
for a Cast device). No player appears and clients are told about none; the settings list it,
disabled. Once the user enables it, it is an available player with a queue, clients are told
about it, and it plays.

- End-to-end: **no**: there is no virtual device that its provider disables by default.
- Proven by: `test_lifecycle.py::test_disabled_by_default_device_is_no_player_until_enabled`

### APPEAR-5 · A device whose first setup fails or is called off is no player

A provider finds the Kitchen speaker, but its setup fails, or is called off halfway, as a new
discovery round does. No player appears, clients are told about none, and nothing of it is
stored. After a failed setup there is still no player after a restart. A setup that was called
off leaves the device free: once its provider finds it again, it is the player Kitchen.

- End-to-end: **no**: it needs a device whose setup fails or stalls on purpose.
- Proven by:
  - `test_attach_detach.py::test_a_new_device_whose_setup_is_called_off_leaves_nothing_behind`
  - `tests/controllers/players/test_attach_detach.py::test_failed_attach_of_a_new_device_leaves_nothing_behind`

### APPEAR-6 · A protocol that rides on another belongs to that protocol's player

A Sendspin bridge rides on the AirPlay receiver of the Kitchen speaker and reports nothing else
about the device. It joins the player of that receiver, however late the receiver is found: while
there is none, it has no player. On the player, the bridge's output names the receiver as the
output it rides on. While the player has a Sendspin output already, a second bridge waits, and
it joins once the provider forgets the first. When the provider forgets the receiver, the bridge
goes with it, and the player goes with its last protocol.

- End-to-end: **possible with** a Sendspin bridge on a Cast or AirPlay receiver of the lab.
- Proven by:
  - `tests/controllers/players/test_identity.py::test_protocol_that_rides_on_another_waits_for_it`
  - `tests/controllers/players/test_protocol_linking.py::test_derived_protocol_attaches_to_the_player_of_the_protocol_it_rides_on`
  - `tests/controllers/players/test_protocol_linking.py::test_derived_protocol_waits_while_its_player_has_a_protocol_of_its_domain`
  - `tests/controllers/players/test_protocol_linking.py::test_waiting_derived_protocol_attaches_once_its_domain_is_free`
  - `tests/controllers/players/test_attach_detach.py::test_removed_protocol_takes_the_protocols_that_ride_on_it_along`

### APPEAR-7 · An AirPlay receiver without a hardware address waits up to 15 s for its device

The AirPlay provider finds the Kitchen receiver, which reports only the address of its host.
For 14 s it is no player and nothing is stored for it; at 15 s it gets a player of its own, and
clients are told about that one player. When the receiver reports the hardware address of its
device during the wait, it gets its player before the 15 s are up. When the Sonos provider finds
the device's own protocol during the wait, the receiver joins the player that protocol gets. The
own protocol of a device never waits.

- End-to-end: **possible with** an AirPlay receiver whose host has no hardware MAC address the
  server can resolve.
- Proven by:
  - `tests/controllers/players/test_identity.py::test_audio_protocol_without_a_hardware_address_waits_for_its_device`
  - `tests/controllers/players/test_identity.py::test_waiting_protocol_gets_its_player_once_its_hardware_address_is_known`
  - `tests/controllers/players/test_identity.py::test_waiting_protocol_joins_the_player_its_native_protocol_creates`
  - `tests/controllers/players/test_identity.py::test_native_protocol_never_waits`

### APPEAR-8 · A player of audio receivers alone has the neutral speaker icon

The Den device has an AirPlay and a Cast receiver and no protocol of its own, the Patio device an
AirPlay receiver alone: both players show the speaker icon. The Office device, an Apple speaker
with AirPlay as its own protocol, a Cast receiver and a Home Assistant media player as a control,
shows the AirPlay icon, also while its AirPlay protocol is away. An icon the user picks replaces
the default.

- End-to-end: **possible with** one host that runs two receivers of different kinds, as for
  APPEAR-2, and a Home Assistant media player.
- Proven by: `test_identity.py::test_a_player_without_a_protocol_of_its_own_has_the_neutral_icon`

### APPEAR-9 · A player of an audio receiver alone takes the name the receiver reports

The Den device is an AirPlay receiver with no protocol of its own. The user renames it in its own
app: the player and its queue take the new name, and it is stored as the name of the player.

- End-to-end: **yes**. Rename a shairport-sync receiver and restart it.
- Proven by: `test_attach_detach.py::test_a_player_of_an_audio_receiver_alone_follows_its_name`

### APPEAR-10 · A set of speakers is a multi-channel player with the layout of its speakers

The Cast provider finds the Living stereo pair. Clients see one player, Living, of the type
multi-channel with the layout stereo; the Den speaker next to it has no layout. A layout the
provider reports later, such as 5.1, shows right away. A provider that still reports a stereo
pair gives a multi-channel player as well.

- End-to-end: **possible with** a Cast stereo pair, or a virtual device that reports one.
- Proven by: `test_lifecycle.py::test_a_multi_channel_player_shows_the_layout_of_its_speakers`

## A device goes away and comes back

A device can go away: switched off, off the network, or its provider reloads. It can also stay
known but not be reachable. Its player stays all the same, with its id, its settings and its
queue. These scenarios say what a client sees meanwhile and which commands the player takes.

### AWAY-1 · A player whose device goes away stays listed

The Sonos provider loses the Kitchen speaker. The player stays in the list, unavailable, with its
queue. Clients get an update of the player, never a removal. After a restart clients are told
about the player before any provider has loaded, and once its provider has loaded the player is
in the list, still unavailable and with its queue.
When the provider finds the speaker again, the player is available again under the same id.

- End-to-end: **yes**. Stop the container of a virtual player, check the player list, restart
  the server, start the container again.
- Proven by:
  - `test_attach_detach.py::test_detached_native_player_stays_listed_unavailable`
  - `test_attach_detach.py::test_detached_native_player_is_listed_also_after_restart`

### AWAY-6 · A device that comes back finds its queue where it was

The Kitchen speaker drops off the network while it plays. Its queue stops and keeps its item and
the position it got to. The provider finds the speaker again, idle: nothing plays by itself, and
the queue still has that item at that position. A resume plays the item from there.

- End-to-end: **yes**. Stop the container of a playing virtual player, start it again, resume.
- Proven by: `test_attach_detach.py::test_a_returning_device_resumes_where_its_queue_was`

### AWAY-36 · A device that plays on while its provider is away keeps the track of its queue

The Kitchen speaker plays its queue as one continuous stream through Home Assistant, which
restarts. The speaker plays on, and is found again playing, without a position. The queue goes on
at the track the speaker plays by then, not at the first track of the stream. A pause of the
speaker, before the restart or after it, is not counted: the queue holds its position.

- End-to-end: **no**: no virtual player plays on while its provider is away.
- Proven by:
  - `test_attach_detach.py::test_a_device_that_plays_on_while_away_keeps_the_track_of_its_queue`
  - `test_attach_detach.py::test_a_pause_is_not_counted_for_a_device_that_returns_without_a_position`

### AWAY-37 · The audio a device still fetches is kept while its provider reloads

The Kitchen speaker fetches the stream of its queue. When its provider reloads, the audio of the
queue is kept, so the track plays to its end, and so are the audio processing details the queue
shows. When the provider loses the speaker, or reloads while the speaker fetches nothing, both are
released at once.

- End-to-end: **no**: no virtual player plays on while its provider is away.
- Proven by:
  - `test_attach_detach.py::test_audio_is_kept_only_for_a_device_that_still_fetches_it`
  - `test_attach_detach.py::test_the_processing_details_of_a_queue_go_with_its_audio`

### AWAY-3 · A command to a player whose device is gone fails, except power on

The provider lost the Den speaker, which has no power control. Play, pause, stop, set volume,
mute and play media each fail as unavailable instead of silently doing nothing. Power on is
accepted without an error.

- End-to-end: **yes**. Stop the container of a virtual player, send each command through the API.
- Proven by:
  - `test_availability.py::test_command_to_an_unavailable_player_raises`
  - `test_availability.py::test_power_on_of_an_unavailable_player_is_accepted`

### AWAY-2 · A player stays available while another of its protocols can play

The Den device is one player with a Snapcast client of its own, an AirPlay receiver and a Cast
receiver. When the Snapcast client can no longer be reached, the player stays available. Its
Snapcast output shows as unavailable, and play goes to the AirPlay or the Cast receiver. The
Snapcast client gets no command.

- End-to-end: **possible with** a virtual player that runs a Snapcast client and an AirPlay
  receiver on one host. Stop only the Snapcast client, then play.
- Proven by: `test_availability.py::test_player_stays_available_on_its_audio_protocols`

### AWAY-35 · A multi-channel player plays on without its subwoofer, not without its main speakers

Kitchen is a multi-channel player of a left and a right Sendspin speaker and a subwoofer. The
subwoofer drops off the network: Kitchen stays available, its left and right speaker play the full
range, and it says the subwoofer is offline. The right speaker drops off: the left one plays both
channels and still leaves the bass to the subwoofer. Once both main speakers are away, Kitchen is
unavailable, although its subwoofer is still there, and it stops playing. So does a player of one
speaker with a subwoofer without that speaker.

- End-to-end: **possible with** three virtual Sendspin speakers combined into Kitchen in the lab,
  and the bass and the channels checked in the captured audio.
- Proven by:
  - `tests/providers/sendspin/test_multi_channel.py::test_a_set_with_a_subwoofer_plays_on_while_a_speaker_is_away`
  - `tests/providers/sendspin/test_multi_channel.py::test_a_set_whose_main_speakers_are_away_is_unavailable`
  - `tests/providers/sendspin/test_multi_channel.py::test_a_playing_set_stops_once_none_of_its_main_speakers_is_left`

### AWAY-7 · A bridge alone does not make a player available

The Den device is an AirPlay receiver with a Sendspin bridge that rides on it. While the receiver
can not be reached, or still needs pairing, the player is unavailable, however available the
bridge reports itself: its bridge output shows as unavailable and play fails as unavailable. Once
the receiver can play, the player is available and plays through the bridge when the user prefers
it.

- End-to-end: **possible with** an AirPlay receiver of the lab that needs pairing, with its
  Sendspin bridge.
- Proven by: `test_availability.py::test_bridge_alone_does_not_make_its_player_available`

### AWAY-8 · A player keeps its stored name while only another protocol of it is there

The Kitchen speaker has its Sonos protocol and a DLNA renderer that reports a long technical name.
While the Sonos protocol is away, also after a restart, the player and its queue keep the name
Kitchen. The speaker is renamed to Study in its own app: once its Sonos protocol is back, the player
is Study. A name the user gives the player stays, whatever its protocols report.

- End-to-end: **possible with** a Sonos speaker of the lab whose Sonos connection the lab can cut
  while its DLNA renderer stays up.
- Proven by: `test_attach_detach.py::test_a_player_keeps_its_stored_name_while_only_another_protocol_is_there`

### AWAY-9 · A player keeps the defaults of its device while the device is away

The Living speaker's protocol hides it in the UI, keeps it from Home Assistant and keeps it
private by default. The speaker goes away: the player is still hidden, not exposed and private,
with the same device info and icon, also after a restart. When the speaker comes back with other
defaults, the player has those from then on, also while it is away again.

- End-to-end: **no**: no player provider of the lab gives a device these defaults.
- Proven by: `test_lifecycle.py::test_a_player_keeps_the_defaults_of_its_device_while_the_device_is_away`

### AWAY-10 · Only the player's own protocol gives it those defaults

The Den player has only an AirPlay receiver and a Sendspin bridge on it, and the Living player has
a WiiM protocol of its own and an AirPlay receiver. Their AirPlay receivers and the bridge would
hide the player, keep it from Home Assistant and keep it private. Neither player is: both are
shown, exposed and not private, while attached, while away and after a restart.

- End-to-end: **no**: no audio protocol of the lab gives a device these defaults.
- Proven by: `test_lifecycle.py::test_only_the_own_protocol_of_a_player_gives_it_its_defaults`

## A speaker on a smart plug

A player on a power control that cuts its power, such as a smart plug, is told so in its settings.
It then stays available while that control is off: a play, a power on or an announcement
switches it on and waits for the start-up time of the player.

### AWAY-24 · A speaker whose plug cuts its power is off while the plug is off

The Den speaker has its Sonos protocol and an AirPlay receiver, and is on a smart plug that is set
to cut its power. The plug is switched off. At once Den shows as available, powered off and idle,
whatever its protocols read: both may have noticed the cut, only its Sonos protocol, or neither. A
volume command is ignored, a seek is refused, and nothing is sent to the device.

- End-to-end: **possible with** a power control the lab can switch and a speaker behind it with
  two protocols, one of which reads available for a while after the power is cut.
- Proven by: `test_power_control.py::test_a_speaker_whose_plug_cuts_its_power_is_off_while_the_plug_is_off`

### AWAY-4 · A player on a power control that cuts its power is switched on through it

The user has the Bathroom player on a smart plug that is set to cut its power, and switches the
plug off, after which the device drops off the network. The player shows as available and
powered off. Power on switches the plug on and returns once the start-up time of the player (30 s)
is over; the player is then powered on and plays. A play on the switched-off player switches it
on as well (AWAY-25).

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by: `test_availability.py::test_offline_device_is_powered_on_through_its_power_control`

### AWAY-25 · A play switches the plug on and waits for the start-up time

Den's plug, which cuts its power, is off. Play switches the plug on, and Den shows as available,
powered on and idle. Its device is back on the network within seconds, but nothing is sent to it
until the start-up time of the player is over, counted from the moment the plug was switched on:
30 s, or the time the user set. Then Den plays, once, through its Sonos protocol. Play media on
the Bathroom player of AWAY-4, whose device has dropped off the network, also switches the plug
on, waits for the start-up time and plays, instead of failing as unavailable.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by:
  - `test_power_control.py::test_a_play_switches_the_plug_on_and_waits_for_the_startup_time`
  - `test_availability.py::test_play_on_a_switched_off_player_powers_it_on`

### AWAY-34 · The play button shows the play while the speaker starts up

Den's plug, which cuts its power, is off, and Den holds the track it played before. The play
button is pressed: for the whole start-up time Den's queue shows that a play is in progress, so
the button spins in the app. Once Den plays, it shows that no more.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by: `test_power_control.py::test_the_play_button_shows_the_play_while_the_speaker_starts_up`

### AWAY-26 · A plug that is switched on elsewhere lets the start-up time run as well

Den's plug, which cuts its power, is off, and someone switches it on in Home Assistant. From that
moment Den starts up: it shows as available, powered on and idle, and a volume command is
ignored. A second report of the plug does not start the time over. A play meanwhile waits for what
is left of the start-up time and does not switch the plug, and then Den plays.

- End-to-end: **possible with** a power control the lab can switch outside of Music Assistant.
- Proven by: `test_power_control.py::test_a_plug_switched_on_elsewhere_lets_the_startup_time_run`

### AWAY-31 · After a server start a plug that is off counts as a power cut

Den's plug cuts its power. The server starts while the plug is on: Den is on at once, and play
starts right away. The server starts while the plug is off: Den shows as available and powered
off, and when the plug is switched on in Home Assistant, Den starts up for its start-up time
before a play starts.

- End-to-end: **possible with** a power control the lab can switch while the server is down.
- Proven by: `test_power_control.py::test_a_server_start_takes_a_plug_that_is_off_as_a_power_cut`

### AWAY-20 · A plug that reads off for a moment lets no start-up time run and does not stop the music

Den's plug, which cuts its power, reads off for some seconds, as Home Assistant reports a plug
while it reloads. Den shows as powered off for that moment. Back on, it does not start up: no
start-up time runs and its protocols are told nothing.

| When the plug reads off, Den | The plug reads on again | Then |
|---|---|---|
| is idle | within seconds | Play starts at once and does not switch the plug. |
| plays its queue, and shows as idle for that moment | within 15 s | Den shows as playing again: its queue was not stopped and the device got no command. |

- End-to-end: **possible with** a power control the lab can switch; for Den playing its queue, a
  power control whose Home Assistant integration the lab can reload while the speaker plays.
- Proven by:
  - `test_power_control.py::test_a_plug_switched_on_again_right_away_lets_no_startup_time_run`
  - `test_power_control.py::test_a_plug_that_reads_off_for_a_moment_does_not_stop_the_music`

### AWAY-28 · The protocols of a speaker are told of a power cut and of the power being back

Den's plug, which cuts its power, is switched off in Home Assistant. Once it has stayed off for
15 s, Den's Sonos protocol and its AirPlay receiver are told that the power was cut; after a power
off through Music Assistant they are told at once. A play switches the plug on, and when the
start-up time is over both are told that the power is back, before anything is played. Den's Sonos
protocol, which only reaches the device again once it is told, plays the music.

- End-to-end: **possible with** a power control the lab can switch and a speaker behind it whose
  provider reconnects when it is told that the power is back.
- Proven by: `test_power_control.py::test_the_protocols_are_told_of_a_power_cut_and_of_the_power_being_back`

### AWAY-29 · A speaker that is not back after its start-up time fails the play with a hint

Den's plug, which cuts its power, is off, and both its protocols noticed. Play switches the plug
on and waits for the start-up time. When neither protocol reaches Den by then, the play fails and
tells the user to raise the start-up time, and Den shows as powered on and unavailable. When its
AirPlay receiver is back and its Sonos protocol is not, Den plays through the receiver.

- End-to-end: **possible with** a power control the lab can switch and a container that stays
  stopped.
- Proven by: `test_power_control.py::test_a_speaker_that_is_not_back_after_its_startup_time_fails_the_play_with_a_hint`

### AWAY-5 · A stop or a power off calls off a power on or a play that waits for the start-up

As in AWAY-4 for the Bathroom player, a power on or a play switches the plug of a speaker on and
waits for the start-up time. Something calls that wait off while the speaker starts up:

| What waits | Called off by | Then |
|---|---|---|
| The user powers on the Bathroom player, which shows as available and powered on meanwhile | The user stops the player | The waiting power on fails as stopped while it was starting up, the plug stays on and the player keeps starting up, idle. When its start-up time is over it is on and idle if its device is back, and unavailable if the device never came. |
| The user plays music on the Bathroom player | The user stops the queue of the player | The play fails as stopped while it was starting up, and nothing is sent to the player, whose device is not there to take a stop. |
| A play on the Den speaker | A power off of Den | It fails that play, switches its plug off again and leaves nothing of the start-up: a play seconds later switches the plug on again and waits a whole start-up time. |
| A play on the Den speaker | Someone switches the plug off in Home Assistant | The play fails as switched off and nothing is left of the start-up: with the plug switched on again seconds later, a play waits a whole start-up time. |

- End-to-end: **possible with** a power control the lab can switch and a container that stays
  stopped.
- Proven by:
  - `test_player_memory.py::test_a_stop_calls_off_a_power_on_that_waits_for_the_startup`
  - `test_power_control.py::test_a_power_off_during_the_startup_switches_the_plug_off_again`
  - `test_power_control.py::test_a_plug_switched_off_during_the_startup_ends_the_play_that_waits`
  - `test_availability.py::test_a_stop_of_a_queue_whose_player_waits_for_its_device_goes_to_no_device`

### AWAY-32 · A change of the power setting ends what was kept about the power of the speaker

Den's plug, which cuts its power, is switched off. Five seconds later, before its power counts as
cut, the user switches the setting off, sets Den's power control to none or picks another plug
that is on, or the plug goes with its provider: Den's protocols are not told that its power was
cut, and a cut at the other plug counts from the moment that plug goes off. The same change while
Den starts up for a play ends that play and leaves nothing of the start-up: with the setting off
the play fails as stopped while it was starting up and a new play starts at once, and with
another plug, which is off, the play fails as switched off and a new play switches that plug on
and waits for a whole start-up time.

- End-to-end: **possible with** two power controls the lab can switch and a change of the player
  settings within the first seconds after the power is cut.
- Proven by:
  - `test_power_control.py::test_a_plug_that_no_longer_cuts_the_power_of_a_speaker_confirms_no_power_cut`
  - `test_power_control.py::test_a_change_of_the_power_setting_during_the_startup_ends_the_play_that_waits`

### AWAY-33 · Protocols told of a power cut are told that it is back once nothing follows it

Den's plug, which cuts its power, is off, and Den's protocols were told that its power was cut.
The user switches the setting off, sets Den's power control to none or picks another plug, or the
plug goes with its provider. Nothing tells the protocols any more when the power is back, so they
are told at once and reach Den by themselves again. The same when the setting is switched off
while Den starts up for a play, which fails as stopped while it was starting up, and after a power
on of Den that failed because the plug did not answer: the power is still cut, and the protocols
still told so, also when they were told while that power on was under way.

- End-to-end: **possible with** a power control the lab can switch, a speaker behind it whose
  provider lets go of it when its power is cut, and a change of the player settings while it is off.
- Proven by:
  - `test_power_control.py::test_protocols_told_of_a_power_cut_are_told_it_is_back_once_nothing_follows_it`
  - `test_power_control.py::test_a_switch_on_that_fails_leaves_the_power_cut_as_it_was`
  - `test_power_control.py::test_a_switch_on_that_fails_keeps_a_power_cut_that_was_told_meanwhile`

### AWAY-30 · A plug that is not set to cut the power is a plain switch

Den is on a smart plug, and its settings offer to say that the plug cuts its power, which is off,
with a start-up time of 30 s. The plug is switched off while the device keeps its power: Den shows
as available and powered off, and a volume command reaches it. Once its protocols no longer reach
the device, Den is unavailable and a play is refused: the plug is not switched on for it, and its
protocols are never told that its power was cut.

- End-to-end: **possible with** a power control the lab can switch and a speaker behind it.
- Proven by: `test_power_control.py::test_a_plug_that_does_not_cut_the_power_is_a_plain_switch`

### AWAY-19 · A speaker that kept its power while its plug reads off plays once the plug reads on

Den's plug only feeds an amplifier, so it is not set to cut the power of the speaker. The plug
reads off while the device is still there. Play switches the plug on, once, and starts as soon as
the plug reports on: there is no start-up time.

- End-to-end: **possible with** a power control the lab can switch that does not cut the power of
  the speaker behind it.
- Proven by: `test_power_control.py::test_a_speaker_that_kept_its_power_plays_once_its_plug_reads_on`

### AWAY-11 · A live announcement to a switched-off player is played once it is on

As in AWAY-4, the Bathroom player is on a smart plug that is switched off. A user speaks a live
announcement to it from the app. The player is accepted, and once the clip is spoken it is
announced on the player, which switches the plug on and waits for the start-up time. The app is
told that the clip played. When the player can not be reached after its start-up time, the app is
told why, never that the clip played.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player, and a client that speaks a live announcement.
- Proven by:
  - `tests/controllers/streams/test_live_announcements.py::test_a_player_switched_off_at_its_power_control_is_accepted`
  - `tests/controllers/streams/test_live_announcements.py::test_a_power_on_that_fails_is_reported_and_not_as_finished`
  - `test_availability.py::test_a_live_announcement_switches_a_switched_off_player_on_first`

## Several devices on one host

One host, such as a Raspberry Pi, can run several players behind one MAC and one IP address.
They stay separate players: an identifier of their own tells them apart, or each of them stands
for a device of its own.

### HOST-1 · Two receivers of one kind on one host are two players

A Raspberry Pi runs two AirPlay receivers, Kitchen and Den, that share its MAC and IP address but
each have an AirPlay id of their own. Kitchen is found and gets a player, then goes away. While it
is away, Den is found: it gets a player of its own instead of Kitchen's. When Kitchen comes back
it returns to its own player. There are two players, each available with its one output. The
same holds for two DLNA renderers that each have a UUID of their own.

- End-to-end: **possible with** two shairport-sync receivers in one container.
- Proven by: `test_identity.py::test_receivers_on_one_host_stay_separate_players`

### HOST-2 · A Squeezelite and a Snapcast client on one host are two players

A Raspberry Pi runs a Squeezelite player, Kitchen, and a Snapcast client, Den. Each stands for a
device of its own and neither ranks above the other, so they are two players. The user can not
merge them either: the merge is refused.

- End-to-end: **possible with** one container that runs Squeezelite and a Snapcast client.
- Proven by:
  - `test_identity.py::test_two_native_protocols_of_one_rank_on_one_host_stay_two_players`
  - `test_identity.py::test_two_players_of_one_rank_on_one_host_can_not_be_merged`

### HOST-3 · A Raumfeld room is the player of its own renderer only

A Raumfeld room, Living, is controlled through its host and reports the DLNA renderer that runs
on that host. Two more speakers of the room, One M Living and One S Living, each have a DLNA
renderer of their own. The room and the host's renderer are one player, Living, named by Raumfeld,
with Raumfeld and DLNA as outputs. Each other renderer is a DLNA player of its own. That holds in
every discovery order, and after a restart with everything found in the reverse order.

- End-to-end: **no**: there is no virtual Raumfeld system.
- Proven by: `test_identity.py::test_a_room_is_the_player_of_its_own_renderer_only`

## Zones of one chassis

A multi-zone amplifier or AV receiver has one network interface: all its zones share one MAC
address and one IP address. Each zone is a player of its own. The receivers of the chassis
(AirPlay, DLNA) either report the zone they play on or report no zone at all. Most examples use a
receiver with a main zone, Living, and a second zone, Patio, plus one AirPlay receiver that knows
nothing of zones.

### ZONE-1 · Each zone of a chassis is a player of its own

The provider of a two-zone amplifier finds Zone 1 and Zone 2, and the AirPlay provider finds a
receiver for each zone that reports its zone. There are two players, each available with its own
zone and the AirPlay receiver of that zone as its outputs. That holds also when the receiver of
Zone 2 is found before the one of Zone 1.

- End-to-end: **no**: there is no virtual multi-zone device.
- Proven by: `test_identity.py::test_zones_of_one_chassis_are_one_player_each`

### ZONE-2 · A receiver that reports no zone plays on the main zone

The AirPlay receiver of the chassis reports no zone. It becomes an output of the main zone's
player, never of the second zone's, whichever of the three is found first. After a restart, with
everything found in the reverse order, each protocol is on the same player again and there are
still exactly two players.

- End-to-end: **no**: there is no virtual multi-zone device.
- Proven by: `test_identity.py::test_a_receiver_without_a_zone_lands_on_the_main_zone`

### ZONE-3 · A receiver found while the main zone is away still belongs to it

The second zone and the main zone are found, then the main zone goes away, or the user disables
its player. Now the AirPlay receiver is found. It does not land on the second zone, which is
there: while the main zone is away it becomes an output of the main zone's player, and while that
player is disabled it waits. Once the main zone is back, or enabled, the receiver is an output of
the main zone.

- End-to-end: **no**: there is no virtual multi-zone device.
- Proven by: `test_identity.py::test_a_receiver_first_seen_without_its_main_zone_still_lands_on_it`

### ZONE-4 · A receiver found again after a removal lands on the main zone again

The AirPlay provider forgets the receiver and finds it again: it is an output of the main zone
again. The user removes the main zone's player: the main zone comes back as a new player with the
receiver as its output, and the second zone keeps its player.

- End-to-end: **no**: there is no virtual multi-zone device.
- Proven by: `test_identity.py::test_a_receiver_lands_on_the_main_zone_again_after_a_removal`

### ZONE-5 · An upgraded install keeps a receiver where it had it

An older version, which did not tell zones apart, stored the AirPlay receiver on the second zone.
After the upgrade it stays there: whether that is the right zone is not known, so nothing moves
it by itself. The main zone and the second zone keep their ids.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_identity.py::test_a_receiver_stored_on_another_zone_stays_there`

### ZONE-6 · Zone players are never merged by themselves

Zone players share the MAC and IP address of their chassis, yet none is ever merged into
another. A zone joins the player of the chassis's AirPlay receiver only when it is the main zone,
also when the receiver is found first. That holds in every discovery order, and no player is ever
announced as removed.

- End-to-end: **no**: there is no virtual multi-zone device.
- Proven by: `test_identity.py::test_unused_zone_players_are_never_merged_by_themselves`

### ZONE-7 · The user puts a receiver that joined the wrong zone right

A chassis where every zone has an AirPlay receiver of its own, and the receivers report no zone:
the first receiver found joins the main zone, the other one becomes a player of its own. Here the
Patio receiver is found before the Living receiver, in every order with the zones, and lands on
Living. The user takes it
off Living and merges its new player into Patio, then merges the Living receiver's player into
Living. After a restart, in either order, every protocol is where the user put it, there are two
players, and no automatic merge undoes it.

- End-to-end: **no**: there is no virtual multi-zone device.
- Proven by: `test_identity.py::test_a_receiver_on_the_wrong_zone_is_put_right_by_hand`

## A speaker and its Home Assistant media player

Home Assistant has a media player for many speakers that also have a provider of their vendor,
here Sonos. That media player, the twin, is a second protocol of the same device. While the
vendor's protocol is switched on, it stands for the speaker and the twin is a control: it is no
output, takes no command and does not make the player available. Most examples use the Kitchen
speaker with its vendor protocol, its twin and its AirPlay receiver.

### TWIN-1 · The twin joins the speaker's player as a control

The vendor protocol, the twin and the AirPlay receiver are found, in any order. They are one
player, named by Sonos, with Sonos and AirPlay as outputs. The vendor protocol is its own
protocol, the twin a control, AirPlay an audio protocol. After a restart, with everything found
in the reverse order, they are the same one player with the same roles.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_home_assistant_twin_is_a_control_of_the_vendor_player`

### TWIN-2 · A speaker that was a player through Home Assistant keeps it when its vendor arrives

Only the twin is found, so it is a player, and the user renames it Kitchen Speaker. Then the
vendor protocol is found. It joins that player: same id and name, now named by Sonos with Sonos as
its output, and the twin becomes a control.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_vendor_protocol_joins_the_player_of_its_home_assistant_twin`

### TWIN-3 · The twin stays a control while the vendor protocol is away

The vendor protocol goes away. The player stays, unavailable, since only the twin reaches the
speaker, and the roles stay as they were. Once the vendor protocol is back it is the same player
with the same roles. The same player and roles are there after the vendor's provider reloads,
and after the user disables the player and enables it again.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_the_twin_stays_a_control_while_the_vendor_protocol_is_gone`

### TWIN-4 · The twin stands for the speaker once the vendor protocol is gone for good

The vendor's provider forgets the speaker, or the user removes that provider. The twin becomes
the own protocol of the same player: available, under the same id, now with the twin's name,
named by Home Assistant and with the twin as its output.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_the_twin_is_the_native_protocol_once_the_vendor_protocol_is_removed`

### TWIN-5 · The twin stands for the speaker while the user has the vendor protocol switched off

The vendor protocol is away, and the user disables the vendor's provider or switches the vendor
protocol off as an output. The twin stands for the speaker again, and the player is available
through it, also after a restart, and plays through it. A provider that is only not loaded, as
after a failed load, leaves the twin a control until the user disables it. Once the user switches
the vendor protocol on again, it ranks above the twin at once: the twin is a control again, and
the player is unavailable while the vendor protocol is away.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_the_twin_is_native_while_the_user_has_the_vendor_protocol_switched_off`

### TWIN-6 · A disabled player has the settings of the protocol that ranks highest

The user disables the player. A setting of the device then reads as the vendor protocol stores
it, not as the twin does, also when the vendor protocol was first found while the player was
already disabled: it does not attach then, and the twin stays stored as the own protocol. While
the user has the vendor's provider disabled, the setting reads as the twin stores it.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by:
  - `test_identity.py::test_the_settings_of_a_disabled_player_are_those_of_its_vendor_protocol`
  - `test_identity.py::test_the_settings_of_a_disabled_player_follow_the_protocol_switched_on`

### TWIN-7 · A vendor protocol that fails its first setup leaves the twin as it was

Only the twin is found, so it is the player. Then the vendor protocol is found, but its setup
fails, or is called off halfway. The player stays as it was: available, under the same id and
name, with the twin as its own protocol and only output, and it plays through the twin.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_vendor_protocol_whose_first_attach_fails_leaves_the_twin_native`

### TWIN-8 · A twin object its provider announces again is not set up again

The Home Assistant provider announces the same twin object again while it is a control. The twin
is not set up a second time, and the roles stay as they were.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_the_twin_object_attached_again_keeps_its_role_and_its_hooks_quiet`

### TWIN-9 · A twin that returns under a new entity id goes back to its own player

An older version stored the speaker and its twin as two players, the twin's named Kitchen (HA).
While the server is down, the user renames the Home Assistant entity. After the start the twin
comes back under the new entity id. It goes to the twin's own player, and the speaker's player
keeps only its Sonos output. The new entity takes over the record of the old one: nothing is
stored for the old entity any more, the new one names the twin's player, and that player keeps
its name. That holds whichever of the two players is listed first.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_twin_under_a_new_entity_id_returns_to_its_own_player`

### TWIN-10 · A removed speaker player comes back as one player with the same roles

The user removes the speaker's player. It comes back as one player under a new id, with the
vendor protocol as its own protocol and the twin as a control.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_removed_player_of_a_speaker_comes_back_with_the_same_roles`

### TWIN-11 · A speaker and a named twin stored as two players stay two

An older version stored the speaker and its twin as two players, and the user named the twin's
player Kitchen (HA), and each player has a setting and a saved queue of its own. After the upgrade
both are there, under their ids and names, each with its own setting and saved queue, and each
with its protocol as its own protocol. An unused twin player is
merged instead (MERGE-5).

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_speaker_and_its_twin_stored_as_two_players_stay_two_players`

### TWIN-12 · A control or output the user picked for the twin is passed over once it is a control

While the twin stood for the speaker, the user picked it as the volume and mute control, or as
the preferred output. Then the vendor protocol arrives and the twin becomes a control. Volume and
mute go where they go when nothing is picked: to the vendor protocol, which is also the volume
control of its own output, or to the AirPlay receiver when the vendor protocol has no volume of
its own. The player plays through the vendor protocol, and the twin gets no command.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_choice_that_names_the_demoted_twin_sends_it_nothing`

### TWIN-13 · Commands to the player never reach the twin

A user who may only use this player sets its volume and powers it on, and a user who may only use
another player is refused. The player plays. Then the vendor protocol goes away, and play fails
as unavailable. The vendor protocol got the volume and the play; the twin got no command at all.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_command_to_the_player_never_reaches_the_twin`

## A device that changes how it is identified

A device can show up under another protocol, its provider can change how it identifies it, or a
protocol can change its role. The device keeps its player.

### IDENT-1 · A device re-flashed to another firmware keeps its player

An ESP32 speaker runs Squeezelite, and the user names its player Kitchen Speaker. It is re-flashed
to Sendspin: the Squeezelite player goes away and a Sendspin client with the same MAC address
appears. The client joins the same player, which keeps its id and name, is named by Sendspin, and
has Sendspin as an available output.

- End-to-end: **possible with** a virtual player whose container switches from Squeezelite to a
  Sendspin client on one MAC address.
- Proven by: `test_identity.py::test_reflashed_device_keeps_its_player`

### IDENT-2 · A device its provider identifies anew keeps its player and settings

The Sendspin provider knew the ESP32 speaker by its MAC address and now knows it by a key, so a
protocol with a new id appears with the same MAC address. It joins the player, which keeps its id
and the name Kitchen Speaker. The new protocol has the settings of the old one, and nothing of the
old protocol is stored any more.

- End-to-end: **no**: it needs a provider that changes how it identifies a device.
- Proven by: `test_identity.py::test_device_with_a_new_protocol_id_keeps_its_player_and_settings`

### IDENT-3 · A protocol that changes its role stays on its player

A Cast TV is found as an audio receiver and later as the device's own protocol, or the other way
round. It stays on its player under the same id, and no player is added or removed.

- End-to-end: **no**: the role comes from how the provider detects the device.
- Proven by: `test_identity.py::test_role_flip_of_a_protocol_keeps_its_player`

## Duplicates, merging and taking a protocol off

A device can end up as two players, when its second protocol is found before what ties it to the
first is known. Two players of one device merge by themselves only while the younger one is
unused; otherwise the user merges them. The player that goes hands its protocols to the one that
stays, which answers to the id of the player that went. A protocol on the wrong player can be
taken off it.

### MERGE-1 · Two players of one device merge into the older one while the younger is unused

A TV's AirPlay and Cast receivers report nothing in common at first, so they are two players, the
AirPlay one the older. Later the AirPlay receiver is found again and now reports the TV's IP
address, which ties it to the Cast receiver. The younger player is unused, so it is merged into
the older: one player under the older id, with AirPlay and Chromecast as outputs. The younger id
keeps answering for it.

- End-to-end: **no**: it needs identifiers that arrive late.
- Proven by: `test_identity.py::test_unused_duplicate_is_merged_into_the_older_player`

### MERGE-2 · A younger duplicate that has been used stays a player of its own

Two TVs, Living TV and Bedroom TV, are two players each. The younger player of Bedroom TV has
played, or the user renamed it. Once the receivers of each TV are tied together, the two players
of Living TV merge, and the younger one is announced as removed. The two players of Bedroom TV
stay apart.

- End-to-end: **no**: it needs identifiers that arrive late.
- Proven by: `test_identity.py::test_used_duplicate_is_not_merged`

### MERGE-3 · The player that goes in a merge is announced as removed

The user merges the player of a TV's Cast receiver into the player of its AirPlay receiver.
Clients are told the Cast receiver's player is removed.

- End-to-end: **possible with** two players that may be one, such as an AirPlay and a DLNA
  receiver.
- Proven by: `test_lifecycle.py::test_the_player_that_goes_in_a_merge_is_announced_as_removed`

### MERGE-4 · The user merges a speaker and its twin

An older version stored the speaker and its twin as two players. The user merges them, keeping
either one, also while the vendor protocol is away. One player is left: it carries the vendor
protocol as its own protocol and the twin as a control, and the id of the other player answers
for it.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_speaker_and_its_twin_stored_apart_can_be_merged_by_hand`

### MERGE-5 · An unused twin player goes into the speaker's player by itself

An older version stored the speaker and its twin as two players. When the user never named the
twin's player, it goes into the speaker's player by itself, as a control. When the user named it,
both players stay.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_twin_stored_apart_is_merged_by_itself_only_while_unused`

### MERGE-6 · A protocol taken off the speaker's player gets a player of its own

The user takes the vendor protocol, or the twin, off the speaker's player. Each is then the own
protocol of a player of its own, and both players are available. Nothing merges them back by
itself, also not after a restart.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_protocol_unlinked_from_a_speaker_stands_on_its_own`

### MERGE-7 · Disabling and enabling the vendor's provider leaves the players as they are

The user merged the speaker and its twin, and took the AirPlay receiver off to a player of its
own. Then the user disables the vendor's provider and enables it again. Both times there are
exactly these two players, the twin stays on the speaker's player, and no player is added or
removed. While the provider is disabled the twin stands for the speaker; once it is enabled the
twin is a control again.

- End-to-end: **no**: the lab has no Home Assistant.
- Proven by: `test_identity.py::test_a_role_change_neither_merges_nor_splits_players`

### MERGE-8 · The user merges two players of one device

A TV's AirPlay and Cast receivers ended up as two players, and the user merges the Cast one into
the AirPlay one. The kept player carries both receivers, also after a restart. Where both
players have a name or a setting, the kept player's stays; a name, a setting, DSP and queue
settings only the other one had are carried over, and nothing of it is stored under its own id
any more. A group that listed it, and a user limited to it, name the kept player from then on.
The kept player keeps its own queue, and the saved queue of the other one goes. When that one
played its own queue, its device is stopped; a group it played in keeps playing, with the kept
player as its member.

- End-to-end: **possible with** two players that may be one, such as an AirPlay and a DLNA
  receiver.
- Proven by:
  - `tests/controllers/players/test_merge.py::test_merged_player_stays_one_player_after_a_restart`
  - `tests/controllers/players/test_merge.py::test_merge_keeps_the_name_and_settings_of_the_kept_player`
  - `tests/controllers/players/test_merge.py::test_merge_carries_over_what_only_the_absorbed_player_has`
  - `tests/controllers/players/test_merge.py::test_merge_moves_group_memberships_and_user_filters`
  - `tests/controllers/players/test_merge.py::test_merge_of_a_player_that_plays_stops_its_queue`
  - `tests/controllers/players/test_merge.py::test_merge_of_a_group_member_keeps_it_in_its_group`
  - `tests/controllers/player_queues/test_queue_ids.py::test_a_merge_deletes_the_queue_of_the_absorbed_player_and_keeps_the_other`

### MERGE-9 · A merged player's old id keeps working for clients

After the merge of MERGE-8 the kept player lists the id of the player that went as a legacy id.
Reading the player or its queue by that id gives the kept player, also after a further merge
into a third player, and a later merge can name either player, the one that goes or the one that
stays, by such an id, also through the API command. Player and queue commands by the old id
reach the kept player. Through the websocket and the HTTP API, a user limited to a player reads
it by its legacy id and moves its queue by it; a user without access to it is refused by that id
too.

- End-to-end: **possible with** two players that may be one, such as an AirPlay and a DLNA
  receiver.
- Proven by:
  - `tests/controllers/players/test_merge.py::test_merged_player_carries_both_protocols_and_answers_to_the_absorbed_id`
  - `tests/controllers/players/test_merge.py::test_chain_of_merges_keeps_every_absorbed_id_resolving`
  - `tests/controllers/players/test_merge.py::test_merge_takes_legacy_ids`
  - `tests/controllers/players/test_merge.py::test_merge_command_takes_legacy_ids`
  - `tests/controllers/players/test_merge.py::test_queue_commands_take_the_id_of_a_merged_player`
  - `tests/controllers/players/test_merge.py::test_player_commands_take_the_id_of_a_merged_player`
  - `tests/controllers/webserver/test_legacy_player_ids.py::test_player_is_read_by_its_legacy_id`
  - `tests/controllers/webserver/test_legacy_player_ids.py::test_queue_is_transferred_from_a_legacy_id`
  - `tests/controllers/webserver/test_legacy_player_ids.py::test_transfer_from_a_legacy_id_needs_access_to_its_player`

### MERGE-10 · A receiver taken off a player gets one of its own, and can be merged back

An AirPlay receiver that reports only the address of its host joined the Kitchen speaker's
player. The user takes it off: it gets a new player, Studio, available with its AirPlay output,
and clients are told about it and its queue. Kitchen keeps its id, name and own output, and an
output choice that named the receiver falls back to its default. Kitchen also keeps its queue with
what is in it, and Studio starts with an empty queue of its own. Found again, also after a
restart, the receiver goes to its new player. When the user merges the two players, the receiver
is back on Kitchen.

- End-to-end: **possible with** an AirPlay receiver on the host of a native player, such as
  shairport-sync next to Squeezelite.
- Proven by:
  - `tests/controllers/players/test_unlink.py::test_unlinked_protocol_gets_a_player_of_its_own`
  - `tests/controllers/players/test_unlink.py::test_unlinked_protocol_leaves_the_queue_with_its_player`
  - `tests/controllers/players/test_unlink.py::test_unlinked_protocol_stays_on_its_player`
  - `tests/controllers/players/test_unlink.py::test_unlink_then_merge_back_puts_the_protocol_back`

### MERGE-11 · A disabled player that goes in a merge is announced as removed

The user disables the player of a TV's Cast receiver, which played, and merges it into the
player of its AirPlay receiver. Clients are told once that the Cast receiver's player is removed,
its saved queue is gone, and so is the DJ of the AI radio on its queue.

- End-to-end: **possible with** two players that may be one, such as an AirPlay and a DLNA
  receiver, one of them disabled.
- Proven by:
  - `test_lifecycle.py::test_a_disabled_player_that_goes_in_a_merge_is_announced_as_removed`
  - `tests/providers/ai_radio/test_queue_dj_player_lifecycle.py::test_a_dj_goes_with_a_disabled_player_that_goes_in_a_merge`

## Restart and upgrade

Players are stored. After a restart a player is back with its id, name and settings, unavailable
until its devices are found again (AWAY-1). An older version stored a player and its own protocol
as one record, and kept universal players over the receivers of a device; its settings are
converted at the first start.

### RESTART-1 · A player of audio receivers only comes back after a restart

The Den TV is one player of its AirPlay and Cast receivers, and the user named it Den TV. After a
restart it is back with its id, its name and both outputs, available, and it plays.

- End-to-end: **yes**. Rename a shairport-sync receiver, restart the server.
- Proven by: `test_lifecycle.py::test_protocol_only_player_is_restored_with_its_id_after_a_restart`

### RESTART-2 · A universal player of an older version comes back as the same player

An older version stored the Den TV as a universal player over its AirPlay and Cast receivers.
After the upgrade it is the same player: its id, the name Den TV, both receivers as outputs, and
available. That holds also when the stored record lacks its list of receivers.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_pre_split_universal_player_config_comes_back_as_the_same_player`

### RESTART-3 · A player whose own protocol was taken off starts as it was

The Living player keeps its id from an older version. Its WiiM protocol was taken off to a player
of its own, and its AirPlay receiver stayed. At the next start it is there with its id, the name
Living Room, its queue settings and its AirPlay receiver, and the WiiM protocol is on its own
player.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_a_player_whose_own_protocol_was_unlinked_stays_at_the_next_start`

### RESTART-4 · What an older version stored in between goes at the next start

The user ran an older version on these settings in between, which stored its own records of the
players. At the next start exactly this version's players are left. Living and Den keep their
ids and protocols, a TV that only the older version saw is found again as a player, and a browser
that connects afterwards is a player under its client id.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_what_an_older_version_stored_goes_at_the_next_start`

### RESTART-5 · The cleanup at start keeps every player of this version

The start removes records that an older version stored, never one of this version. The players of
a twin that is a control (found before its speaker, or kept by a merge), of the zones of a chassis,
and of a receiver the user moved to another zone keep their records at the start, and after a
restart.

- End-to-end: **no**: it is about records an older version stores.
- Proven by: `test_identity.py::test_the_cleanup_at_start_keeps_every_player_of_this_version`

### RESTART-6 · A stored player of a provider that is not installed says so

The settings hold the Patio player of a provider this install does not have, and the Kitchen
player of the Sonos provider, which is installed but not set up. After the start both are
listed, unavailable. Patio gives as its setup reason that its provider is not installed; Kitchen
gives no setup reason.

- End-to-end: **no**: the lab boots fresh, without stored players.
- Proven by: `test_lifecycle.py::test_a_stored_player_whose_provider_is_not_installed_says_so`

### RESTART-7 · The settings of a player whose provider is not installed can be opened

The settings hold the Patio player with two protocols, of two providers this install does not
have. The settings of Patio open, and it is in the list of player settings. Its outputs are
named after the domains of those providers, for lack of a name.

- End-to-end: **no**: the lab boots fresh, without stored players.
- Proven by: `test_lifecycle.py::test_the_settings_of_a_player_whose_provider_is_not_installed_can_be_read`

### RESTART-8 · A provider installed while the server runs counts as installed

The settings hold the Patio player of a provider this install does not have: Patio gives as its
setup reason that its provider is not installed. The provider is installed from a second
providers folder while the server runs. Without a restart Patio gives no setup reason any more,
as the player of a shipped provider that is not set up, and its settings name the provider. Once
the provider is removed again, Patio says again that its provider is not installed.

- End-to-end: **no**: nothing installs a provider into a running server yet.
- Proven by: `test_lifecycle.py::test_a_stored_player_follows_a_provider_installed_or_removed_while_the_server_runs`

### RESTART-9 · A player stored as a stereo pair is a multi-channel player

An older version stored the Living pair with the type stereo pair. After the start Living is a
multi-channel player, also while its device is away, and it is stored as one.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_a_player_stored_as_a_stereo_pair_is_a_multi_channel_player`

### RESTART-10 · After an upgrade each player finds its own queue and queue settings

The Kitchen and Bedroom speakers each had a queue on an older version: its items, the item that
played, its repeat mode and its queue settings. After the upgrade each player has all of that
again once it registers, and nothing of one player's queue goes to the other.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by:
  - `tests/controllers/player_queues/test_queue_ids.py::test_the_saved_queue_and_settings_of_a_player_move_to_its_queue_id`
  - `tests/controllers/player_queues/test_queue_ids.py::test_after_an_upgrade_each_player_finds_its_own_saved_queue_and_settings`

## Removing and disabling

What goes when the user removes a provider, removes a player or disables one. Clients are told
a player is removed, with no data besides its id, only when it is gone for good: removed or merged
into another player (MERGE-3), a speaker that goes up in a set (SET-1), or a browser player that
was only seen or whose queue was cleared (WEB-4, WEB-13); a device that goes away is no removal
(AWAY-1), and neither is disabling a player (REMOVE-4).

### REMOVE-1 · A player outlives the removal of its vendor's provider on its other protocols

The Living player has a WiiM protocol of its own, an AirPlay receiver and a Sendspin client. The
user removes the WiiM provider. The player stays: same id and name, available, now named by
AirPlay, with AirPlay and Sendspin as outputs. No removal is announced.

- End-to-end: **possible with** a host that runs a native player and an AirPlay receiver, such as
  Squeezelite and shairport-sync.
- Proven by: `test_lifecycle.py::test_player_outlives_its_removed_provider_on_its_other_protocols`

### REMOVE-2 · A player with nothing else left goes with its provider

The Living player has only its WiiM protocol. When the user removes the WiiM provider, the player,
its queue and its settings go, and clients are told it is removed.

- End-to-end: **yes**. Remove the provider of a virtual player that has only that protocol.
- Proven by: `test_lifecycle.py::test_player_without_other_protocols_goes_with_its_removed_provider`

### REMOVE-3 · A removed player whose device is still there comes back with its defaults

The user named the Living player Kitchen, then removes it. Clients are told it is removed, and
its saved queue and its queue settings are gone. Its provider finds the device again, and clients
are told about a player added under a new id, available, with the default name Living.

- End-to-end: **yes**. Remove a virtual player whose container keeps running.
- Proven by:
  - `test_lifecycle.py::test_removed_player_of_a_present_device_comes_back_as_new`
  - `test_lifecycle.py::test_a_player_the_user_removes_is_announced_as_removed`
  - `tests/controllers/player_queues/test_queue_ids.py::test_removing_a_player_deletes_its_saved_queue_settings_and_link`

### REMOVE-4 · A disabled player leaves the players and comes back with its id when enabled

The Living player played a track. The user disables it: clients get a last update that it is
disabled and unavailable, also when its power control just switched it off, not that it is
removed; it is no player anymore, and the settings still list it, disabled. The user enables it again: clients are told it is added under the same id, available,
with its queue. A DJ of the AI radio on its queue is still there.

- End-to-end: **yes**. Disable a virtual player and enable it again.
- Proven by:
  - `test_lifecycle.py::test_disabling_a_player_takes_it_out_and_enabling_brings_it_back`
  - `test_lifecycle.py::test_the_last_update_of_a_disabled_player_says_it_is_disabled_and_unavailable`
  - `tests/providers/ai_radio/test_queue_dj_player_lifecycle.py::test_a_dj_stays_on_the_queue_of_a_player_that_is_disabled_and_enabled`

### REMOVE-5 · "Remove all unavailable players" removes only players nothing finds

The user asks the settings to remove all unavailable players. Removed, and named in the answer,
are the players no running provider finds a device of, and a stored player without protocols.
Kept are a player whose device is there but awaits its setup, and a player of a provider that is
not loaded. Right after a start, or after a provider loaded, the request is refused while the
providers still find their devices. A provider that loaded a moment ago holds back its own
players and the stored players without protocols, which any provider may find again, until its
grace ends; the players of the other providers can be removed meanwhile. A dry run names what
would go and changes nothing.

- End-to-end: **yes**. Stop the container of a virtual player, wait past the start, and remove
  all unavailable players.
- Proven by:
  - `tests/controllers/players/test_attach_detach.py::test_remove_unavailable_removes_the_players_whose_devices_are_gone`
  - `tests/controllers/players/test_attach_detach.py::test_remove_unavailable_keeps_a_player_whose_device_needs_setup`
  - `tests/controllers/players/test_attach_detach.py::test_remove_unavailable_is_refused_while_the_providers_find_their_devices`
  - `tests/controllers/players/test_attach_detach.py::test_remove_unavailable_waits_only_for_the_players_of_a_provider_that_just_loaded`
  - `tests/controllers/players/test_attach_detach.py::test_dry_run_of_remove_unavailable_names_what_the_command_removes`

### REMOVE-6 · A removed group is gone for good

The user removes the sync group or the universal group Group Z. Its player, its stored records
and, for a universal group, its stream routes go, and it does not come back when its provider
looks for groups again.

- End-to-end: **yes**. Remove a sync group of two Squeezelite players.
- Proven by:
  - `tests/providers/sync_group/test_lifecycle.py::test_removing_a_group_forgets_it`
  - `tests/providers/universal_group/test_lifecycle.py::test_removing_a_group_forgets_it`

### REMOVE-7 · A player that is not there is announced once when it is removed

The Living player played and is then disabled, or its provider is unloaded, or its speaker is
away and the user removes all unavailable players; or a browser player that played is away. The
user removes it: clients are told once that it is removed, its record and its saved queue are
gone, and so is the DJ of the AI radio on the queue of the disabled one.

- End-to-end: **yes**. Disable a virtual player that played, then remove it.
- Proven by:
  - `test_lifecycle.py::test_a_player_that_is_not_there_is_announced_once_when_it_is_removed`
  - `tests/providers/ai_radio/test_queue_dj_player_lifecycle.py::test_a_dj_goes_with_a_disabled_player_that_is_removed`

## Speakers of a set

A stereo pair or a home theater set is one multi-channel player, delivered by the protocol of its
primary speaker (APPEAR-10). The other speakers of the set have no player: their provider reports
them, and their old players are removed for good. In the examples the Patio speaker, a Sonos
speaker with an AirPlay receiver, goes up in the set of the Living speaker.

### SET-1 · The player of a speaker that goes up in a set is removed for good

Patio plays, on a plug that cuts its power, when its provider reports that it went up in the set
of Living. Clients are told once that Patio is removed. Its record, the records of its protocols,
its DSP and queue settings and its saved queue are gone; its plug gets no command and stays on.
Its providers are not asked to look for it again, so no player comes back for it.

- End-to-end: **possible with** a provider that reports the speakers of its sets (Sonos, WiiM or
  AirPlay), and a stereo pair of it.
- Proven by:
  - `test_speaker_sets.py::test_the_player_of_a_speaker_that_goes_up_in_a_set_is_removed_for_good`
  - `test_speaker_sets.py::test_the_providers_of_a_removed_speaker_do_not_look_for_it_again`

### SET-2 · A speaker of a set that another provider finds again is a new player

The provider reports the set of Living once more, which changes nothing. Then the AirPlay provider
finds the receiver of Patio again: it becomes a new player of its own, which is the user's to
remove.

- End-to-end: **possible with** a provider that reports the speakers of its sets (Sonos, WiiM or
  AirPlay), and a stereo pair of it.
- Proven by: `test_speaker_sets.py::test_a_speaker_of_a_set_that_another_provider_finds_again_is_a_new_player`

### SET-3 · A report that names nothing a set can hold removes nothing

A report for a player id instead of the protocol of a set removes nothing, and so does one that
names a player id instead of a protocol of a speaker, the protocol of the set itself, the protocol
of a group or a protocol of another provider. Neither does a report that comes while the server
shuts down.

- End-to-end: **possible with** a provider that reports the speakers of its sets (Sonos, WiiM or
  AirPlay), and a stereo pair of it.
- Proven by: `test_speaker_sets.py::test_a_report_that_names_nothing_to_remove_removes_nothing`

### SET-4 · Two reports of a set at the same moment remove its speaker once

Two reports of the set of Living come at the same moment, while the AirPlay receiver of Patio takes
its time to detach. Clients are told once that Patio is removed.

- End-to-end: **possible with** a provider that reports the speakers of its sets (Sonos, WiiM or
  AirPlay), and a stereo pair of it.
- Proven by: `test_speaker_sets.py::test_the_same_set_reported_twice_at_once_removes_its_speaker_once`

### SET-5 · A set can be reported while its protocol attaches

The Sonos provider reports the set of Living from the attach of the protocol of Living. Living
attaches, and the player of Patio is removed.

- End-to-end: **possible with** a provider that reports the speakers of its sets (Sonos, WiiM or
  AirPlay), and a stereo pair of it.
- Proven by: `test_speaker_sets.py::test_a_set_reported_while_its_protocol_attaches_removes_its_speaker`

## Browser and app players

A browser or app player has the id of its client and is the same player in every session. Until
it is used, nothing of it but the settings of its queue is stored and it exists only while it is
connected. Once it is used (the user customised it, its queue still has items when its browser
disconnects, or a plugin keeps it for something the user set up), it is stored and stays like the
player of a device: unavailable while its client is away. The examples use a browser connected
through Sendspin.

### WEB-1 · A browser player exists while it is connected and leaves nothing stored

A browser connects: a player appears, and nothing of it is stored. The page reloads: the new
session takes over the same player, with the volume the new session reports, and plays; the old
session gets no command. The browser disconnects: the player is gone, and still nothing is
stored. After a restart there is no player and no stored player.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_session_only_web_player_exists_while_attached`

### WEB-2 · A customised browser player stays listed, unavailable, while its browser is away

The user renames a browser player and plays on it. The browser disconnects: the player stays,
unavailable, with its name, and clients are told it is updated, not removed. After a restart it is
still listed, unavailable, in the players and in the settings. When the browser connects again,
the player is available under the same id, with its name and its queue.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_a_customised_browser_player_stays_listed_while_its_browser_is_away`

### WEB-3 · A browser player has the same id in every session

A browser connects, disconnects and connects again, and after a restart connects once more. Each
time its player has the id of its client, and clients are told about it as added under that id.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_session_only_player_has_the_same_id_in_every_session`

### WEB-4 · A browser player that was only seen is removed when its browser disconnects

A browser connects and disconnects without playing; nobody changed its player. Clients are told
the player is removed, and the settings do not list it. The browser connects again: clients are
told the player is added under the same id.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_a_browser_player_that_was_only_seen_is_removed_when_its_client_disconnects`

### WEB-5 · A browser player stored by an older version keeps its id

An older version stored a browser player. When the user had named it, it is a player after the
upgrade, unavailable, and the settings list it; otherwise it is no player and nothing is listed
until it connects. When it connects it is an available player under its client id, with the
stored name, or else its default name.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_pre_split_session_only_player_comes_back_with_its_id`

### WEB-6 · A browser player the user disabled stays disabled after an upgrade

An older version stored a browser player that the user disabled. After the upgrade, when it
connects, no player appears and no player is announced as added; the settings list it, disabled.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_pre_split_session_only_player_the_user_disabled_stays_disabled`

### WEB-7 · A browser player is offered to a plugin only while it is the plugin's choice

A plugin builds its settings with the server's player pickers: one player, or the players it
connects to. With the Living speaker and a browser connected, the pickers offer Living only. A
browser player that is already the plugin's choice stays offered next to it, so that saving the
form keeps it.

- End-to-end: **possible with** a Sendspin client that connects as a browser player, and the
  settings form of a plugin that uses these pickers.
- Proven by: `test_lifecycle.py::test_a_browser_player_is_offered_to_a_plugin_only_while_it_is_its_choice`

### WEB-8 · The settings list every stored player and every connected player without a record

The settings list the Living speaker, a browser player the user named whose browser is away, and
an app player that is connected and was never changed.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_the_settings_list_every_stored_player_and_every_connected_one`

### WEB-9 · A kept browser player keeps the defaults of its browser while it is away

A browser player is hidden in the UI, not exposed to Home Assistant and private. The user renames
it, and the browser disconnects: the player is still hidden, not exposed and private, with the
same device info and icon, also after a restart and when the browser connects again.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_a_kept_browser_player_keeps_the_defaults_of_its_client_while_away`

### WEB-10 · What the user set on a browser player wins over what its browser gives it

The user shows a browser player in the UI and exposes it to Home Assistant. The browser
disconnects: the player stays shown and exposed, also after a restart, and is still private.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_a_value_the_user_set_on_a_kept_browser_player_wins_over_its_client`

### WEB-11 · A browser player with a DJ stays while its browser is away

The user switches on an AI radio DJ for the queue of a browser player that has not played yet.
The browser disconnects: the player stays, unavailable, and is not removed. When the browser
connects again the queue still has its DJ. Switching the DJ off again does not undo that. A
browser that connects again after an upgrade keeps the DJ it had, also when the AI radio started
before it connected.

- End-to-end: **possible with** a Sendspin client that connects as a browser player and the AI
  radio plugin.
- Proven by:
  - `tests/providers/ai_radio/test_queue_dj_player_lifecycle.py::test_a_dj_keeps_a_browser_player_whose_client_disconnects`
  - `tests/providers/ai_radio/test_queue_dj_player_lifecycle.py::test_a_dj_stored_under_the_id_of_a_player_moves_to_its_queue_when_that_registers`

### WEB-12 · A browser player that played stays listed, unavailable, while its browser is away

A browser plays and disconnects right after, before its queue was saved. Clients are told its
player is updated, unavailable, not removed, and the settings list it, also after a restart. When
the browser connects again, the player is available under the same id, with its queue.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_a_browser_player_that_played_stays_listed_while_its_browser_is_away`

### WEB-13 · A browser player whose queue was cleared is removed when its browser disconnects

A browser plays, and its queue is cleared. When the browser disconnects, there is nothing to keep:
clients are told its player is removed, the settings do not list it, and nothing of its queue
stays saved.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `test_lifecycle.py::test_a_browser_player_whose_queue_was_cleared_is_removed_when_its_client_disconnects`

### WEB-17 · A browser player that goes when its browser disconnects finds its queue settings again

The user sets the queue of a browser player that has not played to repeat, and turns Smart
Shuffle on for it. When the server stops abruptly (a crash) while the browser is connected, the
browser finds its queue as it was. That does not keep the player: when the browser disconnects,
its saved queue goes and nothing of the player stays stored (WEB-4). The settings of its queue
stay: when the browser connects again, its queue has Smart Shuffle on.

- End-to-end: **possible with** a Sendspin client that connects as a browser player.
- Proven by: `tests/controllers/player_queues/test_queue_ids.py::test_a_browser_finds_its_queue_by_its_player_id_with_nothing_stored_for_it`

### WEB-14 · A browser player an older version stored without changes keeps its saved queue

An older version stored a browser player the user never changed, and the queue it played. After
the upgrade it is no player and the settings do not list it, but its queue is still saved. When
the browser connects, it is a player under the same id, with that queue, and when the browser
disconnects again, the player stays, unavailable.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_a_pre_split_browser_player_with_a_saved_queue_is_kept_once_it_connects`

### WEB-15 · A browser player an older version stored is hidden, not exposed and private from the start

An older version stored three browser players: one the user renamed, one the user never touched,
and one the user exposed to Home Assistant. After the upgrade, before any browser connected, the
untouched one is gone, the renamed one is listed, unavailable, hidden, not exposed and private,
and the exposed one is listed the same but exposed. When their browsers connect, nothing of that
changes.

- End-to-end: **no**: the lab has no settings of an older version.
- Proven by: `test_lifecycle.py::test_pre_split_browser_players_keep_the_defaults_of_their_client_from_the_start`

### WEB-16 · A stored browser player with part of its defaults has the generic rest

The record of a browser player holds only that it is hidden, of the defaults its browser gives it.
While the browser is away, the player is hidden, exposed to Home Assistant and not private.

- End-to-end: **no**: no version stores part of these defaults.
- Proven by: `test_lifecycle.py::test_a_stored_player_with_part_of_its_defaults_has_the_generic_rest`

## Commands to a busy player

Playback commands to one player run one at a time: a command waits for the one before it, except
for a track that still loads, which gives way (BUSY-21 to BUSY-25). A volume command has a lock of
its own and does not wait for a play. Moving a queue to another player holds both players until
the other one plays, but not while a switched-off player starts up for it (BUSY-7): a play, a play
of a queue item, stop, resume, next, previous or seek of either queue waits for the move. A pause
and a clear of a queue take no lock and do not wait.

### BUSY-1 · A command waits for the command that holds the player

A play takes 40 s at the Den speaker. A switch to its HDMI input sent right behind it does not
reach the speaker while the play is under way. It does once the play is done, after the play.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_command_waits_for_the_command_that_holds_the_player`

### BUSY-2 · A command behind one that never returns fails as busy after 120 s

A play on the Den speaker never returns. An input switch sent behind it waits 120 s, then fails
with a busy error that names Den, and the input switch does not reach the speaker. The warning
that is logged names what the play waits for. Once the play returns, the player takes commands
again: the input switch reaches the speaker.

- End-to-end: **no**: it needs a device that never answers a command.
- Proven by: `test_commands.py::test_a_command_behind_a_command_that_never_returns_fails_as_busy`

### BUSY-3 · A stop sent to the player a queue moves to stops what the move started

The queue of Den moves to Kitchen, and Den takes 40 s to stop. A stop sent to Kitchen meanwhile
waits for the move. Once Kitchen plays the queue, the stop reaches it, and Kitchen is stopped.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_stop_sent_to_the_target_of_a_transfer_stops_what_the_transfer_started`

### BUSY-4 · A queue that is still starting moves once it plays

A resume of Den takes 40 s at the speaker. The queue of Den, moved to Kitchen meanwhile, moves
once Den plays: Den stops, Kitchen plays the queue, and Den's queue is empty. Den does not go on
playing an empty queue next to Kitchen.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_resume_that_is_still_starting_is_done_before_a_transfer_moves_its_queue`

### BUSY-5 · A queue moved to a player that is still starting a play replaces it after the play

A play takes 40 s at Kitchen. The queue of Den, moved to Kitchen meanwhile, waits for the play:
until it is done Kitchen's queue is the one the play started and Den plays on. Then Kitchen plays
Den's queue, and Den is stopped.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_play_on_the_target_that_is_still_starting_is_done_before_a_transfer_replaces_it`

### BUSY-6 · A queue moved to a player that stays busy stays where it was

A play on Kitchen never returns. The queue of Den, moved to Kitchen, fails with a busy error that
names Kitchen after 120 s. Nothing has moved: Den plays its queue on, and Kitchen keeps the queue
of its play.

- End-to-end: **no**: it needs a device that never answers a command.
- Proven by: `test_commands.py::test_a_transfer_to_a_player_that_stays_busy_fails_and_leaves_both_as_they_were`

### BUSY-7 · A queue moved to a switched-off player holds neither player while it comes on

The Bathroom player is on a smart plug that cuts its power and is switched off. The queue of Den,
moved to Bathroom while Den plays, switches the plug on and waits for the start-up time of
Bathroom. A seek on Den meanwhile runs at once. Once Bathroom has started up, it plays Den's
queue, and Den is stopped.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by: `test_commands.py::test_a_transfer_to_a_switched_off_player_holds_neither_player_while_it_powers_on`

### BUSY-8 · A queue moved to a player that is grouped elsewhere meanwhile still plays there

The queue of Den moves to Kitchen, by a transfer or because Den leaves the group it leads with
Kitchen, and Den takes 40 s to stop. Meanwhile Kitchen joins Office's group, or Downstairs, a
group of Office and Kitchen, takes it: a sync group that starts to play another track, or a
universal group that powers on. The move still completes: Kitchen plays the moved queue and Den
is idle with an empty queue. Kitchen leaves Office's group again; the sync group plays its track
on Office; the universal group is idle. When the group takes Kitchen first and the queue moves
while Office takes 40 s to do its part, Kitchen plays the moved queue as well, and a sync group
still lists it, at the other track. That is a limit, not the intended end: Kitchen plays its own
queue while the sync group still lists it as a member.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by:
  - `test_commands.py::test_a_transfer_whose_target_joins_another_group_meanwhile_still_completes`
  - `test_commands.py::test_a_transfer_whose_target_a_group_takes_meanwhile_still_completes`

### BUSY-9 · A play on the player a queue moved away from waits until the other one plays

Kitchen takes 40 s to start the queue moved there from Den. Den has stopped and its queue is empty
by then, but a play on Den sent meanwhile waits until Kitchen plays, and then plays on Den.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_play_on_the_source_waits_until_the_target_of_a_transfer_plays`

### BUSY-10 · A hand-over whose new leader joins another group meanwhile still completes

Den leads Kitchen and Office, plays its own queue and leaves its group: its queue moves to Kitchen,
the new leader, which takes 40 s to regroup Office, or to start the queue. Meanwhile Kitchen joins
Patio's group. The hand-over still completes, and Den is idle with an empty queue. When Kitchen
joined during the regroup, it leaves Patio's group again, leads Office and plays the moved queue.
When it joined during the start, Kitchen's speaker plays the moved queue while clients see Kitchen
idle in Patio's group, with Office still following it. That is a limit, not the intended end:
Kitchen plays its own queue while it is listed as a member of Patio's group.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_hand_over_whose_new_leader_joins_another_group_meanwhile_completes`

### BUSY-11 · A play request that takes longer than a minute to look up is given up and changes nothing

Kitchen is grouped to Den, which plays. A play on Kitchen never finds out what to play. It holds
Kitchen and Den meanwhile, so a stop of Den sent behind it waits. After 60 s the play fails with
an error that says the lookup took too long. Kitchen is still in the group of Den and its queue
is still empty, neither queue shows an action in progress, and the stop reaches Den at once.

- End-to-end: **no**: it needs a music provider that never answers a lookup.
- Proven by: `test_commands.py::test_a_play_request_that_is_given_up_frees_the_player_and_its_leader`

### BUSY-12 · The minute of a play request does not run while it waits for its turn

A play takes 90 s at the Den speaker. A play of another track sent right behind it waits for it
all that time, longer than the minute it has to look up what to play. It then looks its track up
and plays it.

- End-to-end: **no**: it needs a device that takes that long over a command.
- Proven by: `test_commands.py::test_a_play_request_that_waits_longer_than_a_minute_for_its_turn_still_plays`

### BUSY-13 · A play that its music service refuses fails at once and holds no player

Kitchen is grouped to Den, which plays. A play of two tracks on Kitchen starts the first one,
but its music service asked to wait an hour and refuses. The play fails with that refusal at
once. The second track is not tried and both tracks stay playable in the queue of Kitchen.
Commands sent right behind the play wait for neither player: a second start of the first track
is refused the same way, and a stop reaches Den. Kitchen is still in the group of Den, which
played on until the stop, and neither queue shows an action in progress.

- End-to-end: **no**: it needs a music service that refuses requests for an hour.
- Proven by: `test_commands.py::test_a_play_that_its_music_service_refuses_frees_the_player_and_its_leader`

### BUSY-14 · A group that waits for a member holds no player meanwhile

Downstairs, a sync group or a universal group of Kitchen, Office and Den, is played while Den's
plug is switched off: the plug is switched on and the play waits for Den to start up. A volume
command, a pause or a stop of Downstairs and a play on Kitchen meanwhile run at once and wait
for no lock. A second play of Downstairs waits for the same start-up, not for a lock. A next on
Downstairs, which was paused, returns at once as well and waits for no lock: its queue moves on
to the next track, which starts on all three once Den has started up (GROUP-40).

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player, and a third player of one kind.
- Proven by:
  - `test_group_power_on.py::test_a_group_that_waits_for_a_member_holds_no_player_meanwhile`
  - `test_group_power_on.py::test_a_next_on_a_group_that_waits_for_a_member_runs_at_once`

### BUSY-15 · A Next moves on when media is enqueued right behind it

Den plays the first of its tracks. An automation tops up the queue while the user skips: each of
two quick Nexts has media enqueued right behind it, added, set to play next, or set to replace
what is next. The queue shows the second track and then the third, never one it already left, and
the speaker ends up on the third. The same holds when what is added is a mix, which makes the queue
a dynamic one.

- End-to-end: **yes**. Send the enqueue within a second of the Next.
- Proven by: `test_commands.py::test_a_next_moves_on_when_media_is_enqueued_right_behind_it`

### BUSY-16 · A single Next plays at once, quick Nexts play the track they end on

Den plays the first of four tracks. A Next plays the second track without a wait, and so does a
Next or a Previous 6 s later. A Next within 5 s of another one shows its track at once and plays it
when no further one came in for a second. Den may still be starting the track of the first Next by
then, which can take seconds: it gives that start up, so no press waits for it. Nexts that go on
after the queue shows its last track change nothing: the last track plays. A Previous while Den
still starts a track goes to the one before it, however long that start takes. When Den crossfades
into another track out of the one it plays, a Next that a quick Next breaks off still crossfades
into its track, and the queue keeps showing the track the presses end on, which Den plays next.

- End-to-end: **yes**.
- Proven by:
  - `test_commands.py::test_a_next_or_a_previous_plays_its_track_at_once`
  - `test_commands.py::test_a_next_soon_after_another_one_waits_a_second_for_a_further_one`
  - `test_commands.py::test_quick_nexts_break_off_a_start_that_takes_long`
  - `test_commands.py::test_quick_nexts_on_a_speaker_that_crossfades_play_the_track_they_end_on`
  - `test_commands.py::test_a_previous_goes_further_back_while_a_track_starts_slowly`
  - `test_commands.py::test_nexts_past_the_last_track_play_the_last_track`

### BUSY-17 · A pause or a stop right after a Next halts on the track of that Next

Den takes a few seconds to start a track. The user presses Next, perhaps another Next or a Previous
right after it, and then pauses or stops Den, before the track the queue shows plays. Den is halted
at once and nothing starts by itself. The queue stays on that track, also when Den takes a moment to
stop and still reports the track before it, or a jump in it. A play after that starts that track
from its beginning, also when the pause or the stop had to wait for a command before it. When Den
did not play before the Next, or goes idle before it plays the next track, it is halted as soon as
it reports to play what it was sent. That can be the track of an earlier Next, which the queue does
not go back to.

- End-to-end: **yes**. Send the pause or the stop within a second of the last Next.
- Proven by:
  - `test_commands.py::test_a_pause_or_a_stop_right_after_a_next_stays_on_its_track`
  - `test_commands.py::test_a_pause_or_a_stop_reaches_a_stopped_speaker_that_starts_a_next`
  - `test_commands.py::test_a_stop_reaches_a_speaker_that_goes_idle_before_it_plays_a_next`
  - `test_commands.py::test_a_queue_stays_on_the_track_of_a_next_while_its_speaker_still_stops`
  - `test_commands.py::test_a_position_jump_in_the_track_before_a_next_does_not_move_its_track`
  - `test_commands.py::test_a_pause_or_a_stop_that_waits_behind_a_next_keeps_the_start_of_its_track`

### BUSY-18 · A play while a speaker starts a Next plays the track of that Next

Den plays or is paused, and takes a few seconds to start a track. The user presses Next and, while
Den starts that track, play, resume or a position in the track. Den plays the track of the Next from
its beginning, or from that position for the last one, and is not unpaused on the track before it.
The same goes for a Previous on a queue that played to its end, also when the play comes after a
pause or a stop: the queue does not start over from its first track.

- End-to-end: **yes**. Send the play within a second of the Next.
- Proven by:
  - `test_commands.py::test_a_play_while_a_speaker_starts_a_next_plays_that_track`
  - `test_commands.py::test_a_previous_on_a_finished_queue_stays_on_its_track`

### BUSY-19 · The queue follows its speaker again when nothing plays the track of a Next

Den plays and takes a few seconds to start a track. The user presses Next and, before its track
plays, sends something that ends that Next without playing the queue on. A position past the end of
the track is refused: Den plays its first track on, the queue shows that track, and a pause at Den
itself shows on the queue as well. The same holds when another command keeps Den busy for two
minutes, so that the Next, or a stop behind it, gives up. An input that is selected on Den plays,
and the queue is idle.

- End-to-end: **yes** for the refused position. The input needs a player that has one.
- Proven by:
  - `test_commands.py::test_a_queue_follows_its_speaker_again_after_a_refused_seek_behind_a_next`
  - `test_commands.py::test_a_queue_follows_its_speaker_again_after_a_next_on_a_busy_speaker`
  - `test_commands.py::test_an_input_selected_right_after_a_next_ends_that_next`

### BUSY-20 · A clear while Den starts a track leaves nothing to play

Den plays or is stopped, and takes a few seconds to start a track. The user presses Next, or plays
another track of the queue, and clears the queue before that track plays. Den is stopped, the queue
is empty and shows no track, and tracks that are added after that do not start by themselves. A track
whose music service is still looking it up at the clear does not go to Den at all.

- End-to-end: **yes**. Send the clear within a second of the Next.
- Proven by:
  - `test_commands.py::test_a_clear_right_after_a_next_leaves_nothing_to_play`
  - `test_commands.py::test_a_clear_while_a_track_still_loads_starts_nothing`

### BUSY-21 · A stop or a pause ends a track that still loads

Den plays or is stopped. The user picks another track, and its music service takes 20 s to have it
ready. A stop or a pause in that time halts Den at once: the track never goes to the speaker, the
play ends without an error, and the queue shows that track at its start. A play after that starts
it. The same holds while a live source plays on Den, for a power off, and for a track picked on a
speaker that still plays along with another one. A second pick, a play or a seek that waits behind the
first one ends with it, and so does a Next or a Previous that waits for tracks that are added.

- End-to-end: **possible with** a music provider in the lab that holds a track back for a while.
- Proven by:
  - `test_loading_start.py::test_a_stop_or_a_pause_ends_a_track_that_loads`
  - `test_loading_start.py::test_a_halt_of_a_live_source_ends_a_track_that_loads`
  - `test_loading_start.py::test_a_stop_ends_a_play_of_a_paused_live_source_that_waits`
  - `test_loading_start.py::test_a_halt_of_a_group_member_ends_the_track_it_loads_for_itself`
  - `test_loading_start.py::test_a_stop_or_a_pause_ends_a_start_that_waits_behind_a_track_that_loads`
  - `test_loading_start.py::test_a_command_ends_a_step_that_waits_for_tracks_that_are_added`
  - `test_loading_start.py::test_a_power_off_ends_a_track_that_loads`

### BUSY-22 · Another track takes the place of a track that still loads

While a track loads, the user presses Next or Previous, or picks another track. That one starts right
away and the first one never plays. A Next goes to the track after the one that loaded, a Previous to
the one before it. A Next at the end of the queue has no track to go to: it ends nothing, and skips
no track of a request that is still looked up. One that waits for tracks that are added goes to
those. Of two picks the last one plays, also when the first one takes longer to look up, and also
when it is made on a speaker that is grouped with Den. A queue that is moved to Den, an input that is
selected on it and a live source that starts on it take the place of the track in the same way.

- End-to-end: **possible with** a music provider in the lab that holds a track back for a while.
- Proven by:
  - `test_loading_start.py::test_another_track_takes_the_place_of_a_track_that_loads`
  - `test_loading_start.py::test_a_next_at_the_end_of_the_queue_leaves_the_track_that_loads_alone`
  - `test_loading_start.py::test_a_next_at_the_end_of_the_queue_skips_no_track_of_a_play_request`
  - `test_loading_start.py::test_an_older_pick_does_not_take_the_place_of_a_newer_one`
  - `test_loading_start.py::test_a_next_at_the_end_of_the_queue_goes_to_the_track_that_is_added`
  - `test_loading_start.py::test_a_pick_whose_lookup_takes_long_ends_the_track_that_loads_first`
  - `test_loading_start.py::test_a_pick_on_a_group_member_ends_the_track_that_loads_first`
  - `test_loading_start.py::test_a_request_takes_the_place_of_a_next_once_it_is_looked_up`
  - `test_loading_start.py::test_a_next_leaves_a_pick_alone_that_waits_for_tracks_that_are_added`
  - `test_loading_start.py::test_a_command_on_the_leader_ends_a_pick_on_a_member_that_goes_to_it`
  - `test_loading_start.py::test_a_queue_that_moves_to_a_speaker_ends_the_track_it_loads`
  - `test_loading_start.py::test_a_queue_that_moves_to_a_speaker_ends_a_pick_that_waits_on_it`
  - `test_loading_start.py::test_an_input_ends_a_track_that_loads`
  - `test_loading_start.py::test_a_live_source_ends_a_track_that_loads`

### BUSY-23 · A command that picks nothing else leaves a track that loads alone

While a track loads, the user presses play or resume, goes to a position, or adds a track to the
queue. The track loads on and plays, and the command follows. A track picked on a speaker of a
stopped group plays as well when the group is played while that track is looked up. A track that a
Next or a Previous goes to is not left behind for a track that is added either. The end of a long
pause, which stops a speaker, waits for a track that loads, but not longer for a track that is only
added. The next track that the server starts by itself waits as well: it never takes the place of
what a user picked. A track that took the only stream of its service over from another speaker, which
stopped for it, is not ended by a command on that speaker.

- End-to-end: **possible with** a music provider in the lab that holds a track back for a while.
- Proven by:
  - `test_loading_start.py::test_a_command_that_picks_nothing_else_leaves_a_track_that_loads_alone`
  - `test_loading_start.py::test_a_play_on_the_leader_leaves_a_pick_on_a_member_alone`
  - `test_loading_start.py::test_a_request_that_adds_its_tracks_leaves_a_next_alone`
  - `test_loading_start.py::test_the_end_of_a_long_pause_leaves_a_track_alone_that_loads`
  - `test_loading_start.py::test_a_track_that_is_added_does_not_make_a_pause_last_longer`
  - `test_loading_start.py::test_a_command_on_a_speaker_that_gave_up_its_stream_leaves_the_track_that_took_it_alone`

### BUSY-24 · A command ends a play request that still looks up its tracks

Den plays. The user plays a large playlist, whose tracks take 20 s to look up. A stop, a pause or
another pick in that time acts at once, on what Den plays, and the queue keeps its tracks. A request
that only adds its tracks to the queue is not ended by a stop: they are added. The stop waits for
that, unless only the lookup tells that the request adds its tracks. A station, whose first tracks
are looked up once the queue plays from it, keeps the queue after a stop or a pause, but does not
start: a play after that starts what the queue shows.

- End-to-end: **possible with** a music provider in the lab that holds a lookup back for a while.
- Proven by:
  - `test_loading_start.py::test_a_command_ends_a_play_request_that_looks_up_its_tracks`
  - `test_loading_start.py::test_a_play_after_a_station_was_halted_starts_what_the_queue_shows`
  - `test_loading_start.py::test_a_stop_leaves_a_request_alone_that_adds_its_tracks`

### BUSY-25 · A speaker that goes away ends a track that still loads

Den is gone from the network or removed, or its provider goes, while a track loads for it. The play
ends without an error. When Den comes back its queue shows that track, and a play starts it. A speaker
that only loses its connection for a moment plays the track once it is ready.

- End-to-end: **possible with** a music provider in the lab that holds a track back for a while.
- Proven by: `test_loading_start.py::test_a_speaker_that_goes_ends_a_track_that_loads`

## What a stopped player keeps for a moment

A player that stops still names what it played for a moment, so a playback that is replaced, and
stops for a moment on the way, does not lose its source. In the examples the Den speaker plays a
group's queue.

### KEEP-1 · A stopped player names the source it played for 5 s

The Den speaker stops. For 5 s it still names the group's queue as its source, then its own
queue. The 5 s count from the last stop: a speaker that plays again in between and stops again
gets the full 5 s again.

- End-to-end: **possible with** a source read at margins well inside the 5 s.
- Proven by:
  - `test_player_memory.py::test_a_stopped_player_keeps_its_source_for_5_seconds`
  - `test_player_memory.py::test_stopping_again_starts_the_5_seconds_over`

### KEEP-2 · Playing again within 5 s keeps the source

The Den speaker stops and plays again 3 s later, or is paused 3 s later. It keeps naming the
group's queue as its source, also long after the 5 s.

- End-to-end: **possible with** a source read at margins well inside the 5 s.
- Proven by: `test_player_memory.py::test_playing_again_within_5_seconds_keeps_the_source`

### KEEP-3 · A source chosen after the stop is kept

A second after the Den speaker stops, the user selects the paused queue of the Kitchen player as
its source, which moves it to Den (MOVE-15). Den names its own queue, which holds the Kitchen's
music now, as its source at once, and it is still the source after the 5 s have passed.

- End-to-end: **possible with** a source read at margins well inside the 5 s.
- Proven by: `test_player_memory.py::test_a_source_selected_while_stopped_is_kept`

## Grouping speakers

Players are grouped through the protocol that can carry the group: their own protocol when they
are of one make, else an audio protocol they share, such as AirPlay. Once one member needs that
audio protocol, every member that has it joins on it. Most examples use speakers of
one make that can all group with each other (Kitchen, Office, Den), and speakers of two makes that
share an AirPlay receiver (Lounge, Study).

### GROUP-1 · Speakers of one make group through their own protocol

The user adds Office to Kitchen. Kitchen's own protocol is asked to add Office, by the id its
provider knows Office by. Office shows as synced to Kitchen, and Kitchen lists both as members.

- End-to-end: **yes**. Two Sonos speakers.
- Proven by: `test_grouping.py::test_speakers_of_one_make_group_on_their_own_protocol`

### GROUP-2 · A speaker that can not join is left out, and the rest join

The user adds Garden and Office to Kitchen, but Kitchen can not group with Garden: Office joins,
Garden stays out, and that is logged. A speaker that can not be reached right now is left out the
same way; one that is only switched off at its power control is switched on first (GROUP-28).

- End-to-end: **yes**. Add a stopped player, or a Snapcast client, next to a Squeezelite player.
- Proven by:
  - `test_grouping.py::test_a_speaker_that_can_not_group_with_the_leader_is_left_out`
  - `test_grouping.py::test_an_unavailable_speaker_is_left_out`

### GROUP-3 · A speaker that can not group can not lead

A group change on a speaker without grouping is refused before anything happens: nothing is sent
to it, and it stays idle.

- End-to-end: **yes**. A group change on an MPD player, which offers no grouping.
- Proven by: `test_grouping.py::test_a_speaker_without_grouping_can_not_lead`

### GROUP-4 · A speaker in another group moves over

Office is a member of Den. The user adds Office to Kitchen: Den lets Office go first, then
Kitchen takes it. Office shows as synced to Kitchen.

- End-to-end: **possible with** a third player of one kind.
- Proven by: `test_grouping.py::test_a_speaker_moves_over_from_the_group_it_is_in`

### GROUP-5 · An ungrouped member leaves its group

Kitchen leads Office and Den. The user ungroups Office: Kitchen is asked to let Office go, Office
is synced to nothing, and Kitchen keeps Den.

- End-to-end: **yes**. Ungroup one member of a group of three Squeezelite players.
- Proven by: `test_grouping.py::test_a_member_leaves_its_group_when_it_is_ungrouped`

### GROUP-6 · A member that is powered off or drops off leaves its group

Kitchen leads Office and Den. The user powers Office off: it leaves the group, and Kitchen keeps
Den. A member that can no longer be reached is let go by its leader the same way.

- End-to-end: **yes**. Power off a member, or restart its container.
- Proven by:
  - `test_grouping.py::test_powering_off_a_member_takes_it_out_of_its_group`
  - `test_grouping.py::test_a_member_that_goes_offline_is_let_go_by_its_leader`

### GROUP-61 · A member that is offline can be removed from its group

Office drops off the network while it is a member of a group, and the user takes it out, as the
group editor does. Office is no longer listed, and nothing is sent to it. When Kitchen leads
Office and Kitchen's device still lists it, Kitchen's own protocol is asked to let Office go.
Downstairs, a sync group or a universal group, lists Kitchen and Den from then on. One that plays
stopped listing Office when that dropped off, so there is nothing to take out, and it has Office
again once that is back (GROUP-110, GROUP-115). When Downstairs has a fixed member list, the
removal of Office is refused with the same error as that of Den, which is online.

- End-to-end: **yes**. A universal group of two Squeezelite players: stop the container of one,
  then remove it from the group.
- Proven by:
  - `test_grouping.py::test_an_offline_member_its_leader_still_lists_is_removed`
  - `test_grouping.py::test_an_offline_member_is_removed_from_a_group_player`
  - `test_grouping.py::test_an_offline_member_of_a_fixed_group_is_refused_as_an_online_one`

### GROUP-7 · Ungrouping or powering off an idle leader dissolves its group

Kitchen leads Office and plays nothing. The user ungroups Kitchen: all its members are let go,
and Kitchen lists no members. The same goes for a Kitchen whose queue was stopped halfway into a
track, and for a Kitchen that is powered off or reports itself off: each speaker stands alone with
its own queue. Only a leader taken out in the member list keeps the others together (GROUP-84).

- End-to-end: **yes**. Ungroup the leader of an idle two-player group.
- Proven by:
  - `test_grouping.py::test_ungrouping_an_idle_leader_dissolves_its_group`
  - `test_grouping.py::test_a_stopped_leader_that_is_ungrouped_or_powered_off_dissolves_its_group`

### GROUP-8 · A playing leader that leaves hands its group to a member

Kitchen leads Office and Den and plays its queue. The user ungroups Kitchen, unchecks it in the
member list of the group or switches it off, or Kitchen reports itself off: Kitchen's queue moves
to Office, which plays it as its own queue and leads Den. Kitchen's queue is empty, and Kitchen
is no longer part of the group. Den follows Office the same way when it is an AirPlay speaker that
plays through a Sendspin bridge.

When their protocol lets another speaker lead the session on (AirPlay, Snapcast, Sendspin) and
Office can play the stream as it is, the music never stops: Kitchen steps out of the session,
the queue moves to Office while it plays, at the place it reached, and Office takes Den over. No
speaker is told to stop or to play. A client sees Office playing its queue with the music, and
Kitchen idle with an empty queue; no update shows the music stopped. This works for music that
plays as one stream and for a radio station. A sleep timer set on Kitchen to the end of the track
is cleared, and one that runs for a while stays on Kitchen. Kitchen steps out the same way when
its provider takes it out of the group, as for a speaker that fails while it leads. An Office
whose output channels are set to 5.1 or 7.1 plays the stream as it is too, as the stream of a
group is stereo; when Office is the only speaker left, it plays that stereo stream on until its
next start. Otherwise (GROUP-88) Kitchen stops first, and Office plays the queue again from the
place it stopped.

When their protocol moves the leader's own queue itself (Sonos), the queue is not stopped or
loaded again either: Kitchen steps out of the group, its speakers pick the member that leads on,
Office or Den, and the queue moves to the player of that member while it plays, at the place it
reached. That member leads the other; Music Assistant picks no leader and regroups no one, and
a power off stops nothing: it finds Kitchen idle with the emptied queue. When the queue stays
with Kitchen all the same, Office takes it over and plays it again from the place it was. A
queue that was paused while Kitchen stepped out is taken over without playing, and one that
was cleared stays with Kitchen.

- End-to-end: **possible with** a third player of one kind. The bridge case also needs a player
  with Sendspin next to its own protocol and a Sendspin bridge on an AirPlay receiver of the lab.
  The music that plays on needs three players of a protocol that hands its session over, or
  Sonos speakers for the queue that moves.
- Proven by:
  - `test_grouping.py::test_a_leader_that_leaves_its_playing_group_hands_it_to_a_member`
  - `test_grouping.py::test_a_leader_taken_out_in_the_member_list_hands_its_playing_queue_to_a_member`
  - `test_grouping.py::test_a_member_on_a_sendspin_bridge_follows_the_new_leader`
  - `test_grouping.py::test_a_playing_leader_that_leaves_steps_out_of_its_session_which_plays_on`
  - `test_grouping.py::test_a_leader_that_hands_its_own_queue_over_leaves_it_to_the_member_its_speakers_pick`
  - `test_grouping.py::test_a_leader_whose_speakers_do_not_move_its_own_queue_has_it_played_again_on_a_member`
  - `test_grouping.py::test_a_queue_paused_while_its_leader_steps_out_is_taken_over_without_playing`
  - `test_grouping.py::test_a_queue_cleared_while_its_leader_steps_out_stays_with_that_leader`
  - `test_grouping.py::test_a_client_sees_the_music_play_on_while_its_leader_steps_out`
  - `test_grouping.py::test_a_new_leader_with_dsp_leads_on_where_each_speaker_applies_its_own_dsp`
  - `test_grouping.py::test_a_sleep_timer_of_a_leader_that_steps_out_stays_with_that_leader`
  - `test_grouping.py::test_a_member_on_a_sendspin_bridge_is_led_on_by_the_new_leader`
  - `test_grouping.py::test_a_leader_taken_out_by_its_own_provider_steps_out_of_its_session`
  - `test_grouping.py::test_a_member_set_to_5_1_or_7_1_takes_the_playing_session_over`

### GROUP-88 · A leader steps out of its session only when the member can lead it on as it is

Kitchen leads Office and Den and plays its queue, on a protocol that lets another speaker lead
the session on. Kitchen leaves the group, and in each case below it stops first: Office takes the
queue and Den over and plays the queue again where it played. With a paused or a just stopped
queue nothing plays.

| Kitchen leaves while | Because |
|---|---|
| its queue is paused | there is no stream to keep |
| its queue was just stopped, and Kitchen does not show it yet | the stream is gone |
| its queue steps to its next track after a Next, also on a protocol that moves the leader's own queue itself | the position is about to change |
| the speakers take their next track ahead of time (music or a station), or play track by track, on a protocol that does not move the leader's own queue itself (GROUP-8) | the next track would open through Office |
| the protocol does not let another speaker lead the session on | Office can not lead it |
| Den dropped off, while Kitchen still feeds it | the session is not the group that stays |
| Den is taken out with Kitchen, also on a protocol that moves the leader's own queue itself | the session is not the group that stays |
| Den follows beside the session on another protocol | the session is not the group that stays |
| Den can not play on the session's protocol right now, while Den itself stays available | the session could go on with Den, and the queue with Office |
| Office has its DSP or its room correction on, or other output channels than Kitchen, on a protocol without multi-device DSP that does not move the leader's own queue itself (GROUP-8) | the stream was made for Kitchen |
| Kitchen's or Office's queue mixes in an overlay, on a protocol that does not move the leader's own queue itself (GROUP-8) | the overlay goes with each speaker |

- End-to-end: **possible with** three players of a protocol that hands its session over; the
  case of a speaker that takes its next track ahead of time needs Sendspin players with legacy
  clients disabled.
- Proven by:
  - `test_grouping.py::test_a_leader_that_leaves_a_session_the_member_can_not_lead_on_stops_it_first`
  - `test_grouping.py::test_a_member_taken_out_together_with_its_playing_leader_is_not_led_on`
  - `test_grouping.py::test_a_member_taken_out_with_a_leader_that_hands_its_own_queue_over_is_not_led_on`
  - `test_grouping.py::test_a_leader_that_hands_its_own_queue_over_stops_it_first_while_it_steps_on`
  - `test_grouping.py::test_a_leader_with_a_member_beside_its_session_stops_before_it_hands_it_over`
  - `test_grouping.py::test_a_leader_with_a_member_that_can_not_play_on_the_session_stops_before_it_hands_it_over`

### GROUP-89 · A queue that changes hands while it plays follows only the speaker that took it

Kitchen steps out of its playing session for Office to lead it on (GROUP-8). While Kitchen's
device takes its time, Kitchen reports that its position started over and that it is idle: the
queue plays on from the place it reached. When the track ends while Office takes Den over, the
queue shows the next track as soon as Office has it. When Kitchen's device refuses to step out,
the command fails, and Kitchen keeps its group and its queue, which plays on. When Office's device
refuses to take Den over, the command fails, and Office plays the queue on with Den beside it.

- End-to-end: **no**: it needs a device that is slow to step out of its session, or fails at it.
- Proven by:
  - `test_grouping.py::test_a_queue_changing_hands_follows_no_report_of_its_old_leader`
  - `test_grouping.py::test_a_queue_changing_hands_follows_the_track_that_ended_meanwhile`
  - `test_grouping.py::test_a_leader_whose_step_out_fails_keeps_its_group_and_its_queue`
  - `test_grouping.py::test_a_new_leader_that_fails_to_take_the_others_over_plays_the_queue_on`

### GROUP-92 · A leader that is switched off goes off as soon as it stopped

Kitchen leads Office, plays, and has a power control. The user switches Kitchen off. When Kitchen
plays its queue, it hands the group to Office (GROUP-8) and is switched off as soon as Office plays
on, whether the music plays on in its session or starts again. When Kitchen plays its TV input,
which is no queue to hand over, it lets Office go, stops and is switched off at once. A Kitchen
that still shows that it plays after that is told to stop once more, and is switched off once it
reports back, or after five seconds.

- End-to-end: **yes**. Switch off the playing leader of a group of two Squeezelite players: it
  goes off as soon as the other player plays on, not five seconds later.
- Proven by:
  - `test_grouping.py::test_a_playing_leader_that_is_powered_off_hands_its_group_over_without_a_wait`
  - `test_grouping.py::test_a_leader_that_plays_an_input_lets_its_group_go_and_is_powered_off_without_a_wait`
  - `test_grouping.py::test_a_leader_that_shows_its_stop_late_is_stopped_again_and_waited_for_at_a_power_off`

### GROUP-84 · A leader taken out in the member list hands its stopped queue to a member

Kitchen leads Office and Den, its queue stopped halfway into a track. Office still holds a track
in a queue of its own from before it joined. The user unchecks Kitchen in the member list of the
group: Office takes Kitchen's queue, stopped at the same place, and leads Den. Nothing plays.
Kitchen stands alone with the queue Office had, emptied. Of a group of two, Office stands alone
with Kitchen's queue.

- End-to-end: **yes**. Stop the leader of a two-player group, then take it out with
  `players/cmd/set_members`; a group of three needs a third player of one kind.
- Proven by:
  `test_grouping.py::test_a_leader_taken_out_in_the_member_list_hands_its_stopped_queue_to_a_member`

### GROUP-85 · A leader with an empty queue taken out in the member list leaves the rest grouped

Kitchen leads Office and Den, and its queue has no items. Office still holds a track in a queue
of its own from before it joined. The user unchecks Kitchen in the member list of the group:
Office leads Den and shows its own queue with that track. Nothing moves and nothing plays.
Kitchen stands alone with its empty queue. Of a group of two, Office stands alone with its own
queue, as when the group dissolves. Office keeps its own queue too when Kitchen's speaker still
plays a queue that was cleared without a stop: there is no music to hand over.

- End-to-end: **possible with** a third player of one kind. Clear the leader's queue, then take
  it out with `players/cmd/set_members`.
- Proven by:
  - `test_grouping.py::test_a_leader_with_an_empty_queue_taken_out_in_the_member_list_leaves_the_rest_grouped`
  - `test_grouping.py::test_a_leader_whose_playing_queue_was_cleared_hands_no_queue_over`

### GROUP-86 · A member taken out together with its leader leaves it too

Kitchen leads Office and Den. One command takes both Kitchen and Den out of the group: Office
takes the group over as it does when Kitchen leaves alone (its playing queue plays on at Office,
its stopped queue moves there stopped, with an empty queue nothing moves), and Den leaves Kitchen.
All three stand alone.

- End-to-end: **possible with** a third player of one kind. Take the leader and a member out in
  one `players/cmd/set_members`.
- Proven by:
  `test_grouping.py::test_a_member_taken_out_together_with_its_leader_leaves_it_too`

### GROUP-9 · Speakers of two makes group over an audio protocol they share

Lounge and Study can not group with each other on their own protocols, but each has an AirPlay
receiver. The user adds Study to Lounge: Lounge's AirPlay receiver takes Study's AirPlay
receiver, Study shows as synced to Lounge, and both have their AirPlay receiver as their output.

- End-to-end: **possible with** two virtual players of different kinds that each also run an
  AirPlay receiver on their host.
- Proven by: `test_grouping.py::test_speakers_of_different_makes_group_over_a_shared_audio_protocol`

### GROUP-82 · Members join the audio protocol their group needs, whatever their order

Kitchen and Office are Sonos speakers with an AirPlay receiver, Den is a Sonos speaker without
one, and Study only has AirPlay. The user adds Office and Study to Kitchen, in either order: Study
needs AirPlay, so Kitchen's AirPlay receiver takes Study and Office, and Kitchen's own protocol
takes nobody. Den, added with them, has no AirPlay receiver and joins Kitchen on its own protocol.
Office and Den alone need no AirPlay: they both join Kitchen on its own protocol. A sync group of
Sonos speakers with a Sendspin bridge and a speaker that only has Sendspin plays them all over
Sendspin the same way when it starts.

- End-to-end: **possible with** two Sonos speakers with AirPlay, a Sonos speaker without it and an
  AirPlay receiver; the sync group also needs a Sendspin bridge on the Sonos speakers and a Sendspin
  client.
- Proven by:
  - `test_grouping.py::test_members_join_the_audio_protocol_the_group_needs_in_any_order`
  - `test_grouping.py::test_a_member_without_the_groups_audio_protocol_joins_natively_beside_it`
  - `test_grouping.py::test_members_that_all_group_natively_stay_on_the_leaders_own_protocol`
  - `test_grouping.py::test_a_sync_group_plays_its_speakers_over_the_protocol_one_of_them_needs`

### GROUP-116 · A group plays over the output its leader prefers

Living Room is a receiver with an AirPlay receiver and a Sendspin bridge on it, and the user prefers
the bridge as its output. Kitchen and Office are Sonos speakers with the same two, which can not
group with Living Room on their own protocol. Downstairs, led by Living Room, plays them all over
Living Room's Sendspin bridge, as it does when one of the Sonos speakers leads. Without that
preference it plays over AirPlay, the first output by protocol priority. When Office has no bridge
and is added after Kitchen joined over the bridge, the group moves to AirPlay and Kitchen follows.

- End-to-end: **possible with** a receiver and two Sonos speakers, each with an AirPlay receiver
  and a Sendspin bridge.
- Proven by:
  - `test_grouping.py::test_a_sync_group_plays_over_the_output_its_leader_prefers`
  - `test_grouping.py::test_a_group_on_its_leaders_preferred_output_moves_along_for_a_speaker_without_it`

### GROUP-114 · What players would group on is known without grouping them

Kitchen and Office are Sonos speakers that are not grouped. A provider asks what the two would
play through as a group: Kitchen's own protocol, with Office's on it. For Kitchen alone it is
Kitchen's own protocol with nothing on it. No speaker gets a command for the answer, and a join
afterwards goes as told. A sync group that does not play yet uses it to prepare its first track
for the protocol its members then play on.

- End-to-end: **no**: the answer goes to a provider, a client does not see it.
- Proven by: `test_grouping.py::test_what_players_would_play_through_as_a_group_is_told_without_grouping_them`

### GROUP-10 · A playing leader moves to the protocol a new member needs

Lounge plays through its own protocol. The user adds Study, which can only follow over AirPlay:
Lounge's playback moves to its AirPlay receiver and goes on playing there, with Study.

- End-to-end: **possible with** the setup of GROUP-9.
- Proven by: `test_grouping.py::test_a_native_session_moves_to_the_protocol_a_new_member_needs`

### GROUP-19 · A leader the device pauses during a group change moves without resuming

Lounge plays through its own protocol. The user adds Study, which can only follow over AirPlay.
While Lounge's AirPlay receiver takes Study, Lounge is paused at the device. Study shows as synced
to Lounge and Lounge's output moves to its AirPlay receiver, as in GROUP-10, but nothing resumes
the playback there: the receiver gets no play, and Lounge does not play.

- End-to-end: **no**: the pause has to fall within the group change.
- Proven by: `test_grouping.py::test_a_leader_paused_during_the_join_moves_its_output_without_resuming`

### GROUP-51 · Native members follow their leader onto AirPlay when they have it

Kitchen plays with Office and Den on HEOS, which can not pass AirPlay on to its members. The
user adds Office again and Patio, which only has AirPlay. Kitchen's playback moves to its AirPlay
receiver, which takes Patio and Office in one call. Den has no AirPlay receiver: it leaves the
group, and that is logged as a warning. Speakers whose own group plays on beside AirPlay, such as
Sonos, move the same way: when Study, which only has AirPlay, is added to a Sonos Kitchen that
plays with Office and Den, Office follows over its AirPlay receiver and leaves the Sonos group, and
Den, without one, stays in it. When the same call removes Office, Office leaves the group instead.

- End-to-end: **possible with** two HEOS speakers with AirPlay, a HEOS speaker without it, and an
  AirPlay receiver; for Sonos, the setup of GROUP-82.
- Proven by:
  - `test_grouping.py::test_members_on_the_leaders_own_stream_follow_it_onto_airplay`
  - `test_grouping.py::test_native_members_with_airplay_follow_their_leader_onto_it`
  - `test_grouping.py::test_a_native_member_removed_in_the_same_call_does_not_follow_onto_airplay`

### GROUP-11 · A member that would silence another member is refused

Lounge plays over AirPlay with Study, which only has AirPlay. Garage can only follow over
Sendspin, which Lounge also has; moving the group to Sendspin would leave Study silent. Adding
Garage is refused with an error: Lounge's Sendspin receiver gets no grouping command, Study stays
synced to Lounge and Garage to nothing, and Lounge plays on through its AirPlay receiver.

- End-to-end: **possible with** the setup of GROUP-9 with a Sendspin receiver on Lounge's host,
  plus a player that only has Sendspin.
- Proven by: `test_grouping.py::test_a_protocol_switch_that_would_silence_a_member_is_refused`

### GROUP-117 · A speaker that moves an idle group to another protocol takes its members along

Lounge plays nothing and is grouped with Study and Den over AirPlay. The user adds Garage, which
can only follow over Sendspin, so the group moves there. Study has a Sendspin receiver too and
follows onto it; Den has none and leaves the group, with a warning in the log. Lounge's AirPlay
group is empty afterwards, and a play starts Lounge, Garage and Study over Sendspin.

- End-to-end: **possible with** the setup of GROUP-11, plus a player with both an AirPlay and a
  Sendspin receiver.
- Proven by: `test_grouping.py::test_an_idle_group_that_moves_to_another_protocol_takes_its_members_along`

### GROUP-12 · An AirPlay speaker lets its own members go before it joins another

Attic leads Porch over AirPlay, where a member plays from its leader's own stream. The user adds
Attic to Hall: Attic lets Porch go first, because Porch would be silent once Attic follows Hall.
Then Attic joins Hall.

- End-to-end: **possible with** three AirPlay receivers.
- Proven by: `test_grouping.py::test_an_airplay_speaker_gives_up_its_own_group_before_it_joins_another`

### GROUP-20 · A member is controlled through its leader, and leaves on its own access

Kitchen leads Office and plays. A user who may only use Office pauses Office, resumes it and
stops it: each is refused, as Kitchen owns the playback, and nothing reaches Kitchen. A user who
may use both does the same: the pause, the resume and the stop each reach Kitchen, not Office,
and Kitchen is paused, plays again and stops, with Office still synced to it. The user who may
only use Office ungroups it: Kitchen lets Office go, and Office is synced to nothing.

- End-to-end: **possible with** two Squeezelite players and a user limited to one of them.
- Proven by: `test_grouping.py::test_a_member_is_controlled_through_its_leader_and_leaves_on_its_own_access`

### GROUP-77 · A member of a speaker group of its own shows what the group plays

Den has a Cast and a DLNA receiver and no protocol of its own. The Cast group Downstairs, a
speaker group the Cast devices form themselves, plays on Den's Cast receiver. Den shows that it
plays, and later that it is paused, at the position of Downstairs, as clients and Home Assistant
read it. A group Music Assistant forms of the same member, which takes its state from its
members, leaves Den with its own state. Either way clients see Downstairs as Den's source, by the
id of Downstairs.

- End-to-end: **possible with** a Cast group that holds a Cast receiver of another brand.
- Proven by: `test_grouping.py::test_a_member_of_a_speaker_group_of_its_own_shows_what_the_group_plays`

## Sync groups and their leaders

A sync group is a player of its own whose members are grouped on one of them, its leader, while
it plays.

### GROUP-13 · A sync group that plays groups its members on a leader

The user creates the sync group Downstairs of Kitchen and Office and plays it. Kitchen leads,
Office follows Kitchen, Kitchen shows Downstairs as the group it plays for, and Downstairs plays.
Clients see both members play the queue of Downstairs, by the id of Downstairs.

- End-to-end: **yes**. A sync group of two Squeezelite players.
- Proven by: `test_grouping.py::test_a_sync_group_groups_its_members_on_a_leader_when_it_plays`

### GROUP-87 · A playing sync group streams with the DSP settings of its leader

Downstairs plays with Kitchen leading. The server takes the DSP settings of Downstairs to be those
of Kitchen, which its stream plays with, and those of Office to be its own.

- End-to-end: **no**: no client sees which DSP settings the server looks up for a group.
- Proven by: `test_grouping.py::test_a_playing_sync_group_streams_with_the_dsp_config_of_its_leader`

### GROUP-14 · A player added to a playing sync group joins its leader

Downstairs plays with Kitchen leading. The user adds Den to Downstairs: Den joins Kitchen at once
and is a member of Downstairs.

- End-to-end: **possible with** a third player of one kind.
- Proven by: `test_grouping.py::test_a_member_added_to_a_playing_sync_group_joins_its_leader`

### GROUP-15 · A player added to a sync group's leader joins the group

Downstairs plays with Kitchen leading. The user adds Den to Kitchen itself. The group decides who
joins, so Den becomes a member of Downstairs, which joins it to Kitchen.

- End-to-end: **possible with** a third player of one kind.
- Proven by: `test_grouping.py::test_a_member_change_on_a_sync_groups_leader_goes_to_the_group`

### GROUP-16 · An ungrouped member leaves a playing sync group, which plays on

Downstairs plays with Kitchen, Office and Den. The user ungroups Den: Kitchen lets Den go, Den is
no member of Downstairs any more, and Downstairs keeps playing.

- End-to-end: **possible with** a third player of one kind.
- Proven by: `test_grouping.py::test_ungrouping_a_member_of_a_playing_sync_group_takes_only_that_member_out`

### GROUP-78 · A member that leaves the leader of a dynamic sync group by itself leaves the group

Downstairs is a dynamic sync group of Kitchen, Office and Den, and plays with Kitchen leading. A
member leaves Kitchen outside Music Assistant: Den, a soundbar, switches to its TV input, or Office
is taken out of Kitchen's group in the vendor's app, or leaves it by itself as a Sendspin speaker
does. Once Kitchen has let it go for a moment, it is no member of Downstairs any more, also when
Kitchen is taken out right after it and another member leads by then. Playing Downstairs again
leaves it where it is, and Den keeps playing its TV. Once the other members are ungrouped, Kitchen
last, Downstairs ends without it; it does not lead the group, and ungrouping it then changes
nothing on it. The user adds it to Downstairs to bring it back. All of this holds as well when
Office follows Kitchen natively while Kitchen plays over AirPlay for another member.

- End-to-end: **possible with** a speaker the lab can take out of its group outside Music
  Assistant.
- Proven by:
  - `test_member_left_by_itself.py::test_a_soundbar_that_left_for_its_tv_stays_on_it_when_the_group_plays_again`
  - `test_member_left_by_itself.py::test_a_group_whose_other_members_are_ungrouped_ends_without_the_soundbar`
  - `test_member_left_by_itself.py::test_a_member_taken_out_at_the_device_is_not_taken_back_on_a_new_play`
  - `test_member_left_by_itself.py::test_a_member_taken_out_at_the_device_does_not_lead_once_the_leader_leaves`
  - `test_member_left_by_itself.py::test_a_member_taken_out_at_the_device_right_before_its_leader_is_no_member_any_more`
  - `test_member_left_by_itself.py::test_a_member_taken_out_at_the_device_joins_again_once_the_user_adds_it`
  - `tests/providers/airplay/test_group_native_followers.py::test_a_follower_that_is_taken_out_at_the_device_stays_out`

### GROUP-79 · A member the group lets go of itself, or that comes back by itself, stays a member

Downstairs is a dynamic sync group and plays with Kitchen leading. Kitchen lets members go while
the group itself works on them, and that costs them nothing. The user takes Kitchen out:
Downstairs plays on with Office leading and Den following Office. A member that only has AirPlay
joins: Kitchen moves its members from its own group to AirPlay, and they stay members. An AirPlay
member that lost its stream and is on its way back stays a member as well, and playing Downstairs
again takes it back.

- End-to-end: **possible with** three speakers of one kind and a fourth with AirPlay only.
- Proven by:
  - `test_member_left_by_itself.py::test_the_members_follow_the_member_that_leads_once_the_leader_is_taken_out`
  - `test_member_left_by_itself.py::test_a_member_that_follows_its_leader_onto_airplay_stays_in_the_group`
  - `test_member_left_by_itself.py::test_a_member_that_rejoins_by_itself_is_taken_back_on_a_new_play`

### GROUP-115 · A member of a dynamic sync group that drops off the network joins it again once it is back

Downstairs is a dynamic sync group and plays with Kitchen leading. Office drops off the network:
Downstairs plays on without it, and once Office is back Kitchen takes it back, without a new play.
That holds as well when Kitchen's device let Office go a moment before, when only the AirPlay
receiver of Office is gone while its device can still be reached otherwise, and when the user takes
Kitchen out meanwhile: Den leads then, and takes Office once it is back. When Kitchen is the one
that drops off, another member takes the lead, and takes Kitchen back once that is back, also when
Kitchen plays the music on by itself then, as a Snapcast speaker does. When Kitchen drops off while
Downstairs is paused, when it can not hand the music over any more, or when all of them drop off, as
when the router restarts, Downstairs stops. It has all its members again once they are back.
When the user plays it, it plays on them with Kitchen leading, also when Kitchen's device still
holds the others. The members also keep their place when they drop off while Downstairs has a power
control of its own, is on and plays nothing. When the user takes Kitchen out while it is offline
then, it stays out, also when it was offline before Downstairs was switched on.

Downstairs does not switch Office on for this. When the user switches Office off after it dropped
off, or it comes back switched off, it stays off, and joins Downstairs again once it is on. When
the user plays something else on Office before Downstairs has it back, Office plays that, and joins
Downstairs again once that ended, as in a group with a fixed member list (GROUP-72).

When Office restarts, Kitchen's device can let it go seconds before the old connection to Office
ends, as with Sonos. Office itself still says that it follows Kitchen then, so it stays in
Downstairs and plays along again once it is connected, also with a fixed member list. When Office
says that it follows no one any more, it was taken out in the vendor's app, and it stays out
(GROUP-78, GROUP-80). An AirPlay speaker that restarts loses its stream first, and is known to be
off the network only seconds later, when Music Assistant already tries to get it back. It plays
along again once it is back as well, whether it is Office or Kitchen, unless Downstairs stopped
meanwhile. When it refuses the first connection, it is tried again: five times in about four
minutes, and after that each time it announces itself on the network.

- End-to-end: **yes**. A dynamic sync group of three AirPlay, Sendspin or Snapcast players; take a
  member, the leader, or all three off the network for a while. The restart needs two Sonos
  speakers, one of them on a socket the lab can switch.
- Proven by:
  - `test_member_left_by_itself.py::test_a_member_that_drops_off_the_network_is_taken_back_once_it_is_back`
  - `test_member_left_by_itself.py::test_a_member_that_is_back_but_switched_off_joins_once_it_is_switched_on`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_lost_player_the_user_switches_off_stays_off`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_lost_player_the_user_plays_on_is_not_taken_back`
  - `test_member_left_by_itself.py::test_a_member_its_leader_let_go_is_judged_once_it_tells_itself_what_happened`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_member_that_left_the_network_plays_along_again_once_it_is_back`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_member_that_left_the_network_during_a_command_on_its_group_is_taken_back`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_player_that_restarts_plays_along_again_once_it_is_back`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_player_that_can_not_be_connected_once_it_is_back_is_tried_again`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_pair_that_is_back_on_one_speaker_first_comes_back_to_its_group`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_player_that_was_away_when_its_group_stopped_stays_idle`
  - `test_member_left_by_itself.py::test_a_leader_that_drops_off_the_network_is_taken_back_once_it_is_back`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_leader_that_left_the_network_plays_along_again_once_it_is_back`
  - `tests/providers/airplay/test_group_leader_loss.py::test_a_paused_group_whose_leader_left_the_network_plays_on_all_its_members_later`
  - `test_member_left_by_itself.py::test_a_leader_that_can_not_hand_over_any_more_keeps_its_place`
  - `test_member_left_by_itself.py::test_a_group_whose_speakers_all_drop_off_the_network_plays_once_they_are_back`
  - `test_member_left_by_itself.py::test_a_speaker_off_the_network_is_taken_out_of_a_group_that_is_switched_on`
  - `test_member_left_by_itself.py::test_a_member_off_the_network_is_left_alone_when_another_member_takes_the_lead`

### GROUP-80 · A member that leaves the leader of a fixed sync group by itself stays out until the group plays again

Downstairs is a sync group with a fixed member list of Kitchen, Office and Den, and plays with
Kitchen leading. Office is taken out of Kitchen's group in the vendor's app, or leaves it by itself
as a Sendspin speaker does. It stays a member, but Downstairs plays on without it: neither the
leader's next reports, nor a next item (also one its queue starts once Kitchen went idle for a
moment), nor its return after it dropped off the network, nor Den taking over the session from
Kitchen take it back.
Den, a soundbar, switches to its TV input and leaves Kitchen; once its TV turns off, Downstairs
still plays on without it. The same holds for Kitchen when it is taken out of its own group in the
vendor's app and Den holds the session: Downstairs plays on led by Den, without Kitchen. Playing
Downstairs again after a stop takes the member back. A member that drops off the network instead
joins the playing group once it is back.

- End-to-end: **possible with** a speaker the lab can take out of its group outside Music
  Assistant.
- Proven by:
  - `test_member_left_by_itself.py::test_a_member_taken_out_of_a_fixed_group_at_the_device_stays_out_until_it_plays_again`
  - `test_member_left_by_itself.py::test_a_member_taken_out_of_a_fixed_group_stays_out_when_it_plays_another_item`
  - `test_member_left_by_itself.py::test_a_member_taken_out_of_a_fixed_group_stays_out_when_its_queue_plays_on_after_idle`
  - `test_member_left_by_itself.py::test_a_member_taken_out_of_a_fixed_group_stays_out_once_it_is_back_on_the_network`
  - `test_member_left_by_itself.py::test_a_soundbar_of_a_fixed_group_whose_tv_turns_off_stays_out_while_the_group_plays`
  - `test_member_left_by_itself.py::test_a_member_taken_out_of_a_fixed_group_stays_out_when_another_member_leads`
  - `test_member_left_by_itself.py::test_a_member_of_a_fixed_group_that_drops_off_the_network_is_taken_back_once_back`
  - `test_member_left_by_itself.py::test_a_member_that_reconnects_before_the_fixed_group_reforms_rejoins`
  - `test_member_left_by_itself.py::test_the_leader_that_leaves_a_fixed_group_by_itself_stays_out_until_it_plays_again`

### GROUP-81 · A play of a sync group leaves a soundbar on its TV

Downstairs, a dynamic sync group or one with a fixed member list, has Kitchen, Office and Den, a
soundbar that plays its TV. The user plays Downstairs: Kitchen and Office play, and Den keeps
playing its TV. A dynamic Downstairs drops Den as a member, so neither a change of leader nor its
next play takes Den in. With a fixed member list Den stays a member and is not taken in when its TV
turns off; playing Downstairs again after a stop takes it in. When Kitchen, which leads Downstairs,
is the soundbar on its TV, Office leads instead and Kitchen keeps playing its TV. When all of them
play their TV, Kitchen leads after all.

- End-to-end: **possible with** a soundbar with a TV input.
- Proven by:
  - `test_member_left_by_itself.py::test_a_soundbar_on_its_tv_is_left_to_it_when_the_group_plays`
  - `test_member_left_by_itself.py::test_a_soundbar_on_its_tv_does_not_lead_the_group_when_it_plays`
  - `test_member_left_by_itself.py::test_a_dynamic_group_that_changes_its_leader_leaves_a_soundbar_on_its_tv`
  - `test_member_left_by_itself.py::test_a_group_whose_members_all_play_their_tv_takes_the_first_one_to_lead`

### GROUP-98 · A receiver on its TV input joins a sync group by what it can group with once the group plays on it

Downstairs, a dynamic sync group, is empty. Den, an AV receiver, plays its TV and groups only
through its AirPlay protocol, which the TV keeps out of what it can group with. Downstairs offers
and takes Den, and plays on it. It takes Kitchen, an AirPlay speaker, along with Den, one after the
other or both at once. When Downstairs plays, Den is left to a TV input it lists and Kitchen plays
alone (GROUP-81); on an input it does not list, such as its TV ARC input, Den leads and Kitchen
plays along through the AirPlay protocol of Den. While Downstairs plays the TV input of Den,
selected as its source, it neither offers nor takes Kitchen.

- End-to-end: **possible with** an AV receiver with a TV input and an AirPlay protocol, and an
  AirPlay speaker.
- Proven by:
  - `test_grouping.py::test_an_empty_sync_group_takes_a_receiver_on_its_tv_input_and_plays_on_it`
  - `test_grouping.py::test_a_sync_group_takes_a_receiver_on_its_tv_input_and_another_speaker`
  - `test_grouping.py::test_a_sync_group_that_plays_the_tv_input_of_its_receiver_refuses_another_speaker`

### GROUP-17 · A member of a fixed group can not leave it alone

Downstairs is a sync group with a fixed member list, playing on Kitchen and Office. The user
ungroups Office: that ends the session of the whole group. Downstairs is idle, Office is synced
to nothing, and neither Kitchen nor Office plays for Downstairs any more.

- End-to-end: **yes**. A static sync group of two Squeezelite players.
- Proven by: `test_grouping.py::test_ungrouping_a_member_of_a_fixed_group_ends_the_groups_session`

### GROUP-18 · A returning member of a fixed group rejoins its leader

Downstairs is a sync group with a fixed member list, Kitchen, Office and Den, and plays with
Kitchen leading. Office drops off the network, and Kitchen's device lets it go. When the provider
finds Office again, Kitchen takes it back: Office shows as synced to Kitchen, and Downstairs plays
on.

- End-to-end: **yes**. A static sync group of three Squeezelite players; restart the container
  of a member.
- Proven by: `test_grouping.py::test_a_returning_member_of_a_fixed_group_rejoins_its_leader`

### GROUP-71 · A fixed group ends when a member that dropped off is taken out

Downstairs is a sync group with a fixed member list, Kitchen, Office and Den, and plays. Office drops
off for a moment, and still belongs to Downstairs. Before Downstairs takes it back the user plays
something else on it, selects a source on it, ungroups it or switches it off: Downstairs stops, as it
does when Office plays along, and leaves Office alone. When Office can not be reached, or an
announcement plays on it, Downstairs plays on, and takes it back once it is back.

- End-to-end: **possible with** a device that can be cut off its group for a moment.
- Proven by:
  - `test_grouping.py::test_a_fixed_group_ends_when_a_member_that_dropped_off_is_taken_out`
  - `test_grouping.py::test_a_fixed_group_plays_on_when_a_member_that_dropped_off_can_not_be_reached`
  - `test_announcements.py::test_an_announcement_to_a_member_that_dropped_off_leaves_its_group_playing`

### GROUP-72 · A member of a fixed group that plays something of its own is left alone

Downstairs is a sync group with a fixed member list, Kitchen, Office and Den, and plays. Office drops
off for a moment. Before Downstairs takes it back, it plays something of its own: Downstairs plays on
without it, leaves it alone until that ends and then takes it back.

- End-to-end: **possible with** a device that plays by itself, such as one with a vendor's own app.
- Proven by: `test_grouping.py::test_a_member_of_a_fixed_group_that_plays_something_of_its_own_is_left_alone`

### GROUP-75 · A fixed group does not take back a member while its leader plays an input of its own

Downstairs is a sync group with a fixed member list, Kitchen, Office and Den, and plays. Office drops
off for a moment. Before Downstairs takes it back, Kitchen, a soundbar, switches to its TV input:
Downstairs leaves Office out while Kitchen plays that input. When the user plays Downstairs again,
Office joins it. A leader that names one of its passive sources while it plays the group's stream,
as a WiiM does, still plays Downstairs, so Office is taken back.

- End-to-end: **possible with** a Sonos soundbar that leads the group and switches to its TV input.
- Proven by:
  - `test_grouping.py::test_a_fixed_group_leaves_out_a_member_while_its_leader_plays_an_input_of_its_own`
  - `test_grouping.py::test_a_fixed_group_takes_back_a_member_while_its_leader_reports_a_passive_source`

### GROUP-90 · A sync group that plays nothing plays the input the user selects

Downstairs, a sync group of the soundbars Kitchen and Office, has not played yet or was stopped.
Its source menu offers the inputs of Kitchen, which would lead it. The user selects the TV input:
Office joins Kitchen, and Kitchen switches to its TV. Downstairs stays together while the TV plays,
and lets its members go when the input stays silent.

While Kitchen is switched off at a plug, the menu offers the inputs of Office instead.

- End-to-end: **possible with** two speakers of one kind that have an input to select.
- Proven by:
  - `test_grouping.py::test_an_input_selected_on_an_idle_sync_group_plays_on_its_members`
  - `test_group_power_on.py::test_an_idle_group_offers_the_inputs_of_the_first_member_that_is_on`

### GROUP-48 · A sync group is not led by a member that can group with none of the others

Downstairs is a sync group of Garden, Kitchen and Office, in that order, and Garden shares no
output with the other two. The user plays Downstairs: Kitchen leads, Office follows it, and Garden
is left out, which is logged. A first member that can group with some of the others keeps leading,
whoever could lead more: when Garden can group with Office only, Garden leads Office and the rest
is left out. When no member can group with any other, Downstairs plays on its first member alone.

- End-to-end: **possible with** two Squeezelite players and a third player that has no output in
  common with them, listed first.
- Proven by:
  - `test_grouping.py::test_a_sync_group_is_not_led_by_a_member_that_can_group_with_none_of_the_others`
  - `test_grouping.py::test_a_first_member_that_can_group_with_some_of_the_others_leads_the_sync_group`
  - `test_grouping.py::test_a_sync_group_whose_members_can_not_group_plays_on_its_first_member`

### GROUP-49 · A new leader of a sync group is one that can group with the others

Downstairs plays with Kitchen leading Office and Den. Garden, the next member in its list, was off
the network when it started and came back without an output it shares with them. When Kitchen
leaves the group, Office leads it, Den follows Office, and Garden is left out. A player the user
adds to Downstairs while it does not play is checked against the member that will lead it, not
against a first member that can not lead the others.

- End-to-end: **possible with** three Squeezelite players and a fourth player that loses its
  shared output while it is away.
- Proven by:
  - `test_grouping.py::test_a_sync_group_whose_leader_leaves_is_led_by_a_member_that_can_group_with_the_others`
  - `test_grouping.py::test_a_player_added_to_an_idle_sync_group_is_checked_against_the_member_that_leads`

### GROUP-73 · A sync group whose leader refuses its members does not keep that leader

Downstairs is a sync group of Kitchen and Office, in that order, and Kitchen refuses to take Office
as its member, as a speaker does that is asked to lead a stereo pair. The user plays Downstairs: the
play fails with Kitchen's refusal, Downstairs is not formed and none of its members shows it as
active. The user puts Office first in its settings and plays it again: Office leads and Kitchen
follows it. A member that Kitchen did take before it refused another one is let go again. A
Downstairs that already plays keeps its leader when that leader refuses to take a member back.

- End-to-end: **possible with** a WiiM stereo pair, which another WiiM speaker can not lead.
- Proven by:
  - `test_grouping.py::test_a_sync_group_whose_leader_refuses_its_members_forgets_that_leader`
  - `test_grouping.py::test_a_sync_group_whose_leader_refuses_a_member_lets_the_ones_it_took_go`
  - `test_grouping.py::test_a_formed_sync_group_keeps_its_leader_when_it_can_not_take_a_member_back`

### GROUP-50 · What a member does elsewhere does not cost it its place in a sync group

Downstairs is a sync group of Kitchen, Office and Den, in that order. Members that follow a
leader outside the group when Downstairs plays are released and play in it, with its first
member leading as it would have. A member that plays as the leader of a group of its own does
not take Downstairs over: the first member leads, and that member is left out and keeps playing
with its own group. That also holds when the first member can group with none of the others: it
plays Downstairs alone then. A first member that plays something of its own that it does not
list as an input, which narrows what it can group with for as long as that plays, keeps leading as
well. One that plays an input of its own, such as a soundbar its TV, is left to it (GROUP-81).

- End-to-end: **possible with** three Squeezelite players and a fourth player outside the group.
- Proven by:
  - `test_grouping.py::test_members_that_follow_a_leader_outside_a_sync_group_are_not_passed_over`
  - `test_grouping.py::test_a_member_that_leads_another_playing_group_does_not_take_a_sync_group`
  - `test_grouping.py::test_a_member_that_leads_players_of_its_own_does_not_replace_the_first_member`
  - `test_grouping.py::test_a_first_member_that_plays_a_source_of_its_own_keeps_leading_the_sync_group`
### GROUP-66 · A sync group plays on once its silent old leader lets a member go

Downstairs plays with Kitchen leading over AirPlay, and Office following Kitchen on their own
protocol. Kitchen leaves the group and answers no group command for 36 s, after which its device
lets Office go: Downstairs then plays on, on Office. When Office leaves the group during the wait,
it leaves at once, and nothing plays later. Nor does it when Downstairs is stopped during the wait.
A play on Downstairs during the wait fails instead of waiting along; a later one plays.

- End-to-end: **no**: the device has to be silent for that long.
- Proven by:
  - `test_grouping.py::test_a_sync_group_plays_on_once_its_silent_old_leader_lets_the_member_go`
  - `test_grouping.py::test_a_member_taken_out_while_its_silent_old_leader_holds_it_does_not_start`
  - `test_grouping.py::test_a_sync_group_stopped_while_its_silent_old_leader_holds_a_member_stays_silent`
  - `test_grouping.py::test_a_play_does_not_wait_until_a_silent_old_leader_lets_the_new_one_go`

### GROUP-67 · A leader that plays over another protocol lets its followers go before it stops

Downstairs plays with Kitchen leading over AirPlay, and Office following Kitchen on their own
protocol. Kitchen leaves the group: it first lets Office go and then stops its AirPlay receiver, as
a device can be silent for long on a group command right after that stop. Downstairs plays on, on
Office, two seconds later. The same order applies when both leave at once, and both are free at
once. When Kitchen plays on the protocol Office follows it on, it stops first and lets Office go
then.

- End-to-end: **possible with** two speakers that group on their own protocol and have an AirPlay
  receiver.
- Proven by:
  - `test_grouping.py::test_a_sync_group_plays_on_at_once_when_its_airplay_leader_leaves`
  - `test_grouping.py::test_a_sync_group_whose_airplay_leader_and_its_member_leave_at_once_lets_them_go`
  - `test_grouping.py::test_a_sync_group_leader_on_its_own_protocol_stops_before_it_lets_its_members_go`

### GROUP-68 · A sync group that is stopped between two leaders stays silent

Downstairs plays with Kitchen leading Office and Den. Kitchen leaves the group, which is silent and
plays on two seconds later, with Office leading Den. When Downstairs, Office or the queue of
Downstairs is stopped before that, or Downstairs is ungrouped, nothing plays later and Office and
Den are free again. With fake power control, Downstairs is still on after the stop and keeps Office
and Den. A play on Downstairs plays on from where the music stopped.

- End-to-end: **possible with** three speakers that group on a protocol without a hand-over of the
  playing leader, such as Sonos in a track the speakers do not get as a file.
- Proven by:
  - `test_group_stop.py::test_a_sync_group_that_is_stopped_between_two_leaders_stays_silent`
  - `test_group_stop.py::test_a_powered_sync_group_that_is_stopped_between_two_leaders_stays_on_and_silent`
  - `test_group_stop.py::test_a_sync_group_stopped_between_two_leaders_plays_on_from_there_when_it_is_played`

### GROUP-69 · A group whose speakers just stopped lets them go when it is stopped

Downstairs, a sync group or a universal group of Kitchen and Office, is idle as soon as both have
stopped playing it, and holds them for 10 s more: a sync group once its music has ended, a
universal group while its stream still runs. When Downstairs or Office is stopped in that time, or
Downstairs is ungrouped, Kitchen and Office are free at once. Music that is played on Office in
that time starts at once when Downstairs is a sync group with a fixed member list: Downstairs lets
Office go first. A sync group that is stopped while it plays frees them as soon as Kitchen, its
leader, reports that it let go of Office, also when Kitchen reports its own stop before that.

- End-to-end: **yes**. Two virtual Squeezelite players.
- Proven by:
  - `test_group_stop.py::test_a_group_that_is_stopped_after_its_music_ended_frees_its_members`
  - `test_group_stop.py::test_a_stopped_sync_group_frees_its_members_when_its_leader_reports_late`
  - `test_group_stop.py::test_a_member_of_a_fixed_group_whose_music_ended_plays_its_own_music_at_once`

### GROUP-83 · A group that ends while it plays stops its queue

Downstairs is a dynamic sync group that plays with Kitchen leading. When Kitchen is ungrouped as
its last member, or all its members are removed at once, Kitchen stops and the queue of Downstairs
stops as at a stop of Downstairs, without another command to a speaker. The queue then prepares no
next track, so a music service such as Spotify streams no audio that nobody hears. Once Kitchen is
a member again, a play on Downstairs plays on from where the music stopped. The queue also stops
when a playing Downstairs, a sync group or a universal group, is ungrouped, or when a member of a
sync group with a fixed member list is ungrouped. On a protocol that can not hand the session over,
Downstairs forms anew two seconds after Kitchen left, with the members that are left: its queue
stops as well when they leave before then, or when none of them can lead, as a screen that only
follows the group.

- End-to-end: **yes**. Two virtual Squeezelite players, and once more two AirPlay receivers, whose
  session a member takes over; after the stop the server log shows no next track being prepared.
- Proven by:
  - `test_group_stop.py::test_a_sync_group_whose_last_member_leaves_while_it_plays_stops_its_queue`
  - `test_group_stop.py::test_a_sync_group_whose_last_members_leave_before_it_plays_on_stops_its_queue`
  - `test_group_stop.py::test_a_sync_group_left_without_a_member_that_can_lead_stops_its_queue`
  - `test_group_stop.py::test_a_sync_group_whose_last_member_left_plays_on_from_there_when_it_is_played`
  - `test_group_stop.py::test_a_group_whose_session_is_released_while_it_plays_stops_its_queue`

### GROUP-21 · A group comes back after a restart with its members

The user created the sync group or the universal group Group Z of Player A and Player B, with a
power control. After a restart it is the same player again: available, named Group Z, with its
members and its power.

- End-to-end: **yes**. A sync group of two Squeezelite players; restart the server.
- Proven by:
  - `tests/providers/sync_group/test_lifecycle.py::test_a_new_group_comes_back_with_its_members_after_a_restart`
  - `tests/providers/universal_group/test_lifecycle.py::test_a_new_group_comes_back_with_its_members_after_a_restart`

## Members of a universal group

A universal group hands its music to each of its members. Its settings name its members, and
other speakers can join it and leave it, unless it has a fixed member list.

### GROUP-108 · A speaker that joined a universal group plays along at every start, one that left it at none

Downstairs is a universal group of Kitchen and Office whose members can change. The user adds Den,
while Downstairs is idle or plays: Den plays along, also with what Downstairs starts afterwards,
be it the next track, other music, a play after a pause or a stop, or an announcement. The user
takes a member out, in the member list or by ungrouping it: that speaker stops, the others play
on, and it gets nothing of what Downstairs starts afterwards. A speaker that plays its own music
plays on when it is taken out of an idle Downstairs. When Downstairs is created without members,
it plays on the speakers that joined it.

- End-to-end: **yes**. A universal group of two Squeezelite players, and a third one that joins.
- Proven by:
  - `test_universal_group_members.py::test_a_speaker_that_joined_a_universal_group_plays_along_at_every_start`
  - `test_universal_group_members.py::test_a_speaker_that_left_a_universal_group_stays_out_at_every_start`
  - `test_universal_group_members.py::test_a_speaker_that_leaves_an_idle_universal_group_plays_its_own_music_on`
  - `test_universal_group_members.py::test_a_universal_group_created_without_members_plays_on_those_that_joined`

### GROUP-109 · No speaker joins or leaves a universal group with a fixed member list

Downstairs is a universal group with a fixed member list, Kitchen and Office, and plays. Den can
not be added to it, and Office can not be taken out. An ungroup of Office stops Downstairs, as it
stops a sync group with a fixed member list (GROUP-17). A play of Downstairs after that is on both
again.

- End-to-end: **yes**. A static universal group of two Squeezelite players, and a third player.
- Proven by: `test_universal_group_members.py::test_a_universal_group_with_a_fixed_member_list_keeps_its_configured_members`

### GROUP-110 · A member that can not be reached keeps its place in a universal group

Den, a member of the universal group Downstairs, is offline when Downstairs starts, or goes while
it plays: Den drops off the network, or the smart plug that cuts its power is switched off.
Downstairs plays on Kitchen and Office. Den comes back, and plays along from the next start of
Downstairs on, whether its members can change or not. Den keeps its place as well when it drops off
while Downstairs has a power control of its own, is on and plays nothing. When the user takes Den
out while it is offline, it stays out.

- End-to-end: **yes**. A universal group of three Squeezelite players; restart the container of a
  member.
- Proven by:
  - `test_universal_group_members.py::test_a_member_that_can_not_be_reached_keeps_its_place_in_a_universal_group`
  - `test_universal_group_members.py::test_a_member_that_drops_off_a_universal_group_that_is_on_keeps_its_place`
  - `test_universal_group_members.py::test_an_offline_member_that_is_taken_out_of_a_universal_group_stays_out`

### GROUP-111 · A universal group is back to its configured members after a restart or a change of its settings

Den joined Downstairs, a universal group that is configured with Kitchen and Office, and Office
left it. After a restart, or once the settings of the idle Downstairs are saved, its members are
Kitchen and Office again. Settings that are saved while Downstairs plays leave its members alone,
unless the user edited which members it is configured with: it plays on those from its next start
on. A Downstairs with a power control has Office back once it is switched off and on again, and
keeps Den. When Office left because the user switched it off, at a smart plug that cuts its power,
the power on of Downstairs switches that plug on.

- End-to-end: **yes**. A universal group of two Squeezelite players, and a third one that joins;
  restart the server.
- Proven by:
  - `test_universal_group_members.py::test_a_universal_group_is_back_to_its_configured_members`
  - `test_universal_group_members.py::test_settings_saved_while_a_universal_group_plays_only_change_members_that_were_edited`
  - `test_universal_group_members.py::test_a_universal_group_that_is_switched_on_has_its_configured_members_back`
  - `test_universal_group_members.py::test_a_universal_group_that_is_switched_on_switches_on_a_configured_member_that_left`

### GROUP-112 · A universal group leaves another group the speakers it does not take

Downstairs, a universal group of Kitchen, Office and Den, plays. Upstairs, a universal group of
Den, starts: Den leaves Downstairs, which plays on, on Kitchen and Office. When a universal group
of all speakers starts while Downstairs plays, Downstairs would be left without members. So
Downstairs, which can be a sync group as well, stops and keeps its members, and a later play of it
is on them again.

- End-to-end: **yes**. Two universal groups that share a Squeezelite player.
- Proven by:
  - `test_universal_group_members.py::test_a_universal_group_plays_on_without_a_speaker_another_group_takes`
  - `test_universal_group_members.py::test_a_group_keeps_its_speakers_when_a_universal_group_takes_all_of_them`

## A group that switches its members on

A speaker that is switched off at a power control that cuts its power is switched on first: the
group that is started, or the leader or group it is added to, waits until it has started up. In
the examples Den's plug is set to cut its power.

### GROUP-22 · A group waits for the members it switches on and starts once

Downstairs is a sync group, with a fixed member list or not, or a universal group of Kitchen,
Office and Den. One of them, or all three, are on a smart plug that cuts their power and is
switched off. The user plays Downstairs: the plugs are switched on and the play waits. No speaker
gets a command while they start up, also not one whose device is back on the network already.
When their start-up time is over, Downstairs starts once, on all three.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player, and a third player of one kind.
- Proven by: `test_group_power_on.py::test_a_group_waits_for_its_switched_off_members_and_starts_once`

### GROUP-23 · Every command that starts a group waits for its members, also while the group plays

Downstairs is a group with a fixed member list, a sync group or a universal group. A command that
starts it switches Den's plug on and waits, and Downstairs starts on all three once Den has started
up.

| Downstairs | A command that starts it | Meanwhile |
|---|---|---|
| holds music in its queue, and Den's plug is switched off | a play, a resume or a play of an item of its queue, sent to the queue or to the player, or a queue that is transferred to it from Bedroom | after a transfer, Bedroom plays on until Downstairs starts |
| plays on Kitchen and Office: Den's plug refused to switch on when it started, and works again by now | a play of other music on it, a play or a resume of its queue or a play of another item of it, or a transfer of the queue of Bedroom to it | Kitchen and Office play on until Downstairs starts again |
| started without Den as in the row above and still reads as playing while its queue does not play: Kitchen plays something of its own instead, or, for a sync group, Kitchen and Office play the track out | a resume of its queue | — |

A power on of Downstairs when it has a power control of its own switches the plug on as well, and
Downstairs is on once Den has started up. A group whose members can change let Den go when it
started without it: while it plays it has no member to switch on, and Den is a member again once
it has stopped (GROUP-24).

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player; for a group that plays, a power control the lab can switch and
  can make refuse.
- Proven by:
  - `test_group_power_on.py::test_every_command_that_starts_a_group_waits_for_its_members`
  - `test_group_power_on.py::test_a_group_that_is_powered_on_waits_for_its_members`
  - `test_group_power_on.py::test_a_queue_that_is_transferred_to_a_group_waits_for_its_members`
  - `test_group_power_on.py::test_a_start_of_a_group_that_plays_waits_for_its_members`
  - `test_group_power_on.py::test_a_queue_that_is_transferred_to_a_group_that_plays_waits_for_its_members`
  - `test_group_power_on.py::test_a_resume_of_a_group_that_still_reads_as_playing_waits_for_its_members`

### GROUP-33 · A group that is played again waits for what is left of a start-up

Den needs a minute to start up. The user plays Downstairs, which switches Den's plug on and
waits, and stops it. The plug stays on and Den keeps starting up: it shows as available and
powered on. The user plays Downstairs again before Den has started up: nothing starts yet, and
Downstairs starts on all three when Den's start-up time, counted from the moment its plug was
switched on, is over. The plug is not switched a second time.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by: `test_group_power_on.py::test_a_new_start_after_a_stop_waits_for_what_is_left_of_the_startup`

### GROUP-39 · A play on a member that goes to its group waits for the members of the group

Downstairs, a group with a fixed member list, plays on Kitchen and Office, without Den, whose plug
works again. Office is set to send what is played on it to its group. The user resumes the queue
of Office, plays an item of it, or media is played on Office: that starts Downstairs, so Den's plug
is switched on, the command waits, and Downstairs plays on all three once Den has started up.
Without that setting, as a player is by default, Office is taken out of Downstairs and plays alone:
Den's plug stays off and nothing waits.

- End-to-end: **possible with** a power control the lab can switch and can make refuse.
- Proven by:
  - `test_group_power_on.py::test_a_play_on_a_member_that_goes_to_its_group_waits_for_the_members_of_the_group`
  - `test_group_power_on.py::test_a_play_on_a_member_that_leaves_its_group_switches_no_member_on`

### GROUP-40 · A next, a previous or a seek on a group that does not play waits for its members

Downstairs played on Kitchen and Office: Den's plug refused to switch on when it started, and
works again by now. Downstairs is paused or stopped. The user presses next or previous, or seeks
or skips within the track: that makes Downstairs play, so Den's plug is switched on and nothing
plays yet. A next and a previous return at once and show the other track, a seek waits, and none
of them holds a player meanwhile. Once Den has started up, Downstairs plays that track, or from
that position, on all three. A second next while the first one waits moves the queue on once
more: the plug is switched once and Downstairs starts once, with the last track. A sync group
whose members can change has no member to switch on while it is paused (GROUP-23). Den, when it
is in no group and switched off, refuses a next, a previous and a seek.

- End-to-end: **possible with** a power control the lab can switch and can make refuse.
- Proven by:
  - `test_group_power_on.py::test_a_step_or_a_seek_on_a_group_that_does_not_play_waits_for_its_members`
  - `test_group_power_on.py::test_a_step_or_a_seek_on_a_paused_group_player_holds_no_lock_while_it_waits`
  - `test_group_power_on.py::test_two_nexts_during_one_wait_start_a_group_once_with_the_last_item`
  - `test_group_power_on.py::test_a_switched_off_player_refuses_a_step_and_a_seek`

### GROUP-42 · A source that is selected on a group switches a member on only when it plays

Den's plug is switched off, and Downstairs, a group with a fixed member list, plays on Kitchen and
Office or is idle. The user selects the queue of Downstairs, or the paused queue of Bedroom, which
moves to Downstairs (MOVE-15), as its source: neither starts anything, so Den's plug stays off and
nothing waits. The user selects a live source of a plugin on Downstairs, or plays it on the queue
of Downstairs: that starts Downstairs, so Den's plug is switched on, the command waits, and the
source plays on all three once Den has started up.

- End-to-end: **possible with** a power control the lab can switch and can make refuse, and a
  plugin with a live source.
- Proven by:
  - `test_group_power_on.py::test_a_selection_of_a_queue_switches_no_member_on`
  - `test_group_power_on.py::test_a_selection_of_a_source_that_plays_waits_for_the_members_of_a_group`

### GROUP-91 · An input that is selected on a group stays that of the member that offered it

Kitchen comes before Office in the idle sync group Downstairs, and is switched off at its plug. So
the source menu of Downstairs offers the TV input of Office. A user who may use Office and not
Kitchen selects it: Kitchen's plug is switched on and the command waits. Once Kitchen has started
up it joins Office, and Office switches to its TV, whether or not Kitchen has a TV input too. That
also holds when the user selects the queue of Downstairs, or the input again, while Kitchen starts
up. When the user takes Office out of Downstairs meanwhile, the command is refused.

A client can also name an input of Kitchen, which the menu does not offer while Kitchen is off. Once
Kitchen has started up it leads Downstairs and plays that input, but not for a user who may not use
Kitchen: the command is refused.

- End-to-end: **possible with** a power control the lab can switch, and two speakers of one kind
  that have an input to select.
- Proven by:
  - `test_group_power_on.py::test_an_input_selected_on_a_group_is_that_of_the_member_that_offered_it`
  - `test_group_power_on.py::test_an_input_is_refused_when_its_member_is_taken_out_meanwhile`
  - `test_group_power_on.py::test_an_input_that_a_power_on_brings_needs_access_to_its_member`

### GROUP-57 · A start tells the protocols of a member that its power is back

Den, a member of Downstairs, is on a smart plug that cuts its power, and its Sonos protocol
noticed the cut. Once Den is up again, the protocol would only reach it on a reconnect minutes
later. The user plays Downstairs: the plug is switched on, and when Den's start-up time is over
its Sonos protocol is told that the power is back and reaches the device. Downstairs then starts
once, on all three.

- End-to-end: **possible with** a power control the lab can switch and a Chromecast behind it,
  switched off long enough for its reconnect to back off.
- Proven by: `test_power_control.py::test_a_start_tells_the_protocols_of_a_member_that_its_power_is_back`

### GROUP-24 · A member that is not back after its start-up time, or whose power control refuses, is left out

Den's plug is switched off, and the user plays Downstairs. It is logged once that Den is left out
of Downstairs, and Downstairs starts on Kitchen and Office.

| What goes wrong | Downstairs starts on Kitchen and Office | Afterwards |
|---|---|---|
| The play switches Den's plug on, but Den's device does not come back | when Den's start-up time is over: nothing plays while it runs | Den, whose plug is on by then, shows as unavailable. With the plug switched off again, a later play of Downstairs switches it on and waits once more. |
| Den's plug does not answer | at once | The plug works again and the user plays Downstairs once more: the plug is switched on, and Downstairs starts on all three once Den has started up. |

- End-to-end: **possible with** a power control the lab can switch and a container that stays
  stopped; for a plug that does not answer, a power control that refuses a command.
- Proven by:
  - `test_group_power_on.py::test_a_member_that_does_not_come_online_is_left_out`
  - `test_group_power_on.py::test_a_power_control_that_refuses_leaves_the_member_out`

### GROUP-65 · A group none of whose members can play fails to start

Downstairs, a sync group with a fixed member list or not, or a universal group of Kitchen, Office
and Den, is played while all three are switched off and their plugs do not answer. The play fails:
no speaker gets a command, and Downstairs and its queue stay idle, with all three as members. The
plugs work again and the user plays another track: the plugs are switched on, and Downstairs
plays on all three once they have started up.

- End-to-end: **possible with** a power control the lab can switch and can make refuse.
- Proven by: `test_group_power_on.py::test_a_group_none_of_whose_members_can_play_fails_and_waits_for_them_at_its_next_start`

### GROUP-26 · A stop of the group calls off the start that waits

The user plays Downstairs, which switches Den's plug on and waits. The user stops Downstairs,
pauses it or powers it off, through the player or its queue; a Downstairs with a power control of
its own still reads as off while it waits. The play fails as unavailable and nothing starts, also
not on Kitchen and Office. Den's plug stays on and Den keeps starting up: once it has started up,
Den is idle and in no group.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by: `test_group_power_on.py::test_a_stop_of_the_group_calls_off_the_start_that_waits`

### GROUP-27 · A command on a member reaches the start of the group that owns its playback

Downstairs, a sync group with a fixed member list, plays on Kitchen and Office: the plug of Den
did not answer when it started. Downstairs is paused, and the plug works again. The user presses
play on Office, which goes to Downstairs: Den's plug is switched on and the play waits. The user
presses stop on Office: the play fails, Downstairs is stopped, and Den stays idle when it has
started up.

- End-to-end: **possible with** a power control that refuses a command.
- Proven by: `test_group_power_on.py::test_a_command_on_a_member_reaches_the_start_of_the_group_that_owns_its_playback`

### GROUP-60 · A switch-on that ends badly once the plug switched lets the member start up

Den, a member of Downstairs, is on a smart plug that cuts its power, and its protocol was told
that the power was cut. A play of Downstairs switches the plug on, and Home Assistant has not
answered that when the user stops Downstairs: the play is called off. When the plug reported on
before the stop, the power is on and Den starts up all the same: once its start-up time is over
its protocol is told that the power is back, and Den is on and available. When the plug reports on
after the stop, the start-up time runs from then, and when it never does, the power of Den is
still cut. A power on of Den alone that fails, or is cancelled, once the plug reported on lets the
start-up time run in the same way.

- End-to-end: **possible with** a power control whose answer the lab can hold back while it
  switches, and a stop of the group in that moment.
- Proven by:
  - `test_power_control.py::test_a_stop_while_the_plug_of_a_member_is_switched_on_loses_no_power_cut`
  - `test_power_control.py::test_a_switch_on_that_ends_badly_once_the_plug_switched_lets_the_startup_time_run`

### GROUP-41 · A next or a seek that waits for a member can be called off

As in GROUP-40: Downstairs does not play, and a next has switched Den's plug on and waits. The
user stops Downstairs, pauses it or powers it off: nothing starts, also not when Den has started
up. Den's plug stays on, and the server logs nothing above the debug level for it. A play after
that starts the track of the next from its beginning. A clear of the queue calls the next off as
well: tracks added after it do not start by themselves. A seek or a skip that waits is ended by a
stop the same way and fails as called off; a skip that was called off does not add to a later one.

- End-to-end: **possible with** a power control the lab can switch and can make refuse.
- Proven by:
  - `test_group_power_on.py::test_a_stop_during_the_wait_of_a_next_starts_nothing`
  - `test_group_power_on.py::test_a_clear_during_the_wait_of_a_next_starts_nothing`
  - `test_group_power_on.py::test_a_stop_during_the_wait_of_a_seek_ends_the_seek_and_starts_nothing`

### GROUP-43 · A start during the wait of a next takes the place of that next

Downstairs holds three tracks, played the first on Kitchen and Office, without Den, and is paused
or stopped. The user presses next: the queue moves to the second track, Den's plug is switched on
and nothing plays yet. Before Den has started up, the user resumes or plays Downstairs, plays
other media or the third track on it, seeks, or transfers the queue of Bedroom to it. That start
waits for Den as well, and the next is gone. Once Den has started up every speaker gets one
stream: of the second track for a resume and a play, from its beginning, and for a seek, from the
position asked for; of the media, the third track or the queue of Bedroom otherwise. Nothing is
played on top of it afterwards, and Den's plug is switched once. The same holds for a live source
that is played on the queue of Downstairs or selected on Downstairs, and for media that is played
on Downstairs itself. A
user who may not use Downstairs is refused and leaves the next in place: it plays the second
track once Den has started up.

A speaker that is in no group waits for nobody, but a next soon after another one still holds its
track back for a second (BUSY-16). Bedroom went to the second of its three tracks with a next and
is paused on it. The user presses next again and, within that second, play: the third track starts
from its beginning, once, and Bedroom is not unpaused on the second.

- End-to-end: **possible with** a power control the lab can switch and can make refuse, for the
  live source a plugin that has one, and for the refusal a user limited to one player. The play
  within a second of a next needs no more than a player with a pause of its own.
- Proven by:
  - `test_group_power_on.py::test_a_start_during_the_wait_of_a_next_takes_its_place`
  - `test_group_power_on.py::test_media_that_is_not_of_the_queue_takes_the_place_of_a_next_that_waits`
  - `test_group_power_on.py::test_a_user_without_access_to_a_group_leaves_a_next_that_waits_in_place`
  - `test_group_power_on.py::test_a_play_right_after_a_next_on_a_paused_speaker_starts_the_next_track`

### GROUP-44 · A next that waits never plays an item the queue has left

Downstairs holds three tracks and is stopped, and Den's plug is switched off. The user plays the
third track or seeks, which switches the plug on and waits, and presses next meanwhile, which
waits as well. When Den has started up the play or the seek goes first: the third track plays, or
the second one from the position of the seek, with one stream for every speaker, and the next,
which still waits at that moment, plays nothing on top of it. Or the user presses next, which
waits for Den, and presses next once more in the last moment before Den's start-up time is over:
Downstairs starts once, with the third track, and not with the second one first.

- End-to-end: **possible with** a power control the lab can switch and can make refuse.
- Proven by:
  - `test_group_power_on.py::test_a_next_during_the_wait_of_a_start_plays_nothing_on_top_of_it`
  - `test_group_power_on.py::test_a_second_next_in_the_last_moment_of_the_wait_starts_a_group_once`

### GROUP-59 · The pause timeout does not end a paused group whose play waits for a member

Downstairs, a sync group with a fixed member list, is paused on Kitchen and Office: Den's plug
did not answer when it started, and works again. Ten seconds later the user presses play: Den's
plug is switched on and the play waits for Den to start up, for longer than what is left of the
pause timeout. Downstairs is not stopped when that timeout ends: it stays paused, and once Den
has started up it starts once, on all three. That goes as well for speakers without a pause of
their own, which the pause stops while Downstairs shows as paused. Without a play, Downstairs is
stopped when the pause timeout ends, and Den's plug stays off. When the user stops Downstairs while the play waits, the
play fails and Downstairs is stopped; when the user pauses it instead, the play fails, Downstairs
is still paused, and it is stopped when the pause timeout has passed since that pause.

- End-to-end: **possible with** a power control the lab can switch and can make refuse, and a
  speaker behind it that needs longer to start up than the pause timeout lasts.
- Proven by:
  - `test_group_power_on.py::test_a_play_of_a_paused_group_that_waits_for_a_member_outlasts_the_pause_timeout`
  - `test_group_power_on.py::test_a_paused_group_that_nobody_plays_is_stopped_at_the_pause_timeout`
  - `test_group_power_on.py::test_a_play_of_a_paused_group_that_is_called_off_leaves_the_pause_timeout_in_force`

### GROUP-28 · A switched-off speaker that is added is waited for and added once, unless it is not back or the addition is ended

Kitchen leads Office, or the sync group or universal group Downstairs of the two plays. Den's
plug is switched off. The user adds Den, with either command that groups players: the plug is
switched on and the command waits, while Kitchen and Office play on and get no command for Den.

| While the command waits | What happens |
|---|---|
| Den starts up | Once Den has started up, Den is added once and plays along. |
| Den's device does not come back | When Den's start-up time is over it is logged once that Den is left out of Kitchen or Downstairs, which plays on. Den is not added. |
| The user removes Den again, or stops Kitchen or Downstairs | The addition ends at once and adds nothing. When Den has started up, it gets no command and is in no group. Its plug stays on. |

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player, and a third player of one kind; for a device that does not come
  back, a power control the lab can switch and a container that stays stopped.
- Proven by:
  - `test_group_power_on.py::test_a_switched_off_speaker_that_is_added_is_waited_for_and_added_once`
  - `test_group_power_on.py::test_a_speaker_that_is_added_and_does_not_come_online_is_left_out`
  - `test_group_power_on.py::test_an_addition_that_waits_for_a_speaker_can_be_ended`

### GROUP-31 · A queue that plays on by itself switches no member on

Downstairs, a sync group with a fixed member list or a universal group, played its queue out on
Kitchen, Office and Den. Someone switches off Den's plug, which here is a plain switch. The queue
then plays on without a command: music is added to it, its dynamic source hands back new tracks, or
a track was added behind its flow stream. Downstairs plays on Kitchen and Office without waiting,
and Den's plug stays off.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by: `test_group_power_on.py::test_a_queue_that_the_server_plays_on_switches_no_member_on`

### GROUP-34 · An announcement to a group switches no member on

Den's plug is switched off, and Downstairs is idle, plays or is paused on Kitchen and Office. An
announcement to Downstairs plays on Kitchen and Office: Den's plug stays off and nothing waits
for Den, also not when Downstairs plays on afterwards. The same holds for an announcement to
Kitchen alone while Downstairs plays: Kitchen leaves Downstairs for the clip, and the restore
that follows switches nothing on.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player, and a client that sends an announcement.
- Proven by:
  - `test_group_power_on.py::test_an_announcement_to_a_group_switches_no_member_on`
  - `test_group_power_on.py::test_an_announcement_to_a_member_switches_no_other_member_on`

### GROUP-35 · A play, a next, a previous or a seek on a group that plays already switches no member on

Downstairs plays on Kitchen and Office: Den's plug refused to switch on when it started, and
works again by now. A play is ignored, as on any player that plays already, and a next, a
previous, a seek and a skip move within what plays: Den's plug stays off, nothing waits, and
Downstairs plays on. Neither does the server switch Den on when it restarts Downstairs for a
changed setting of the player or of its queue, or for changed DSP settings while Downstairs plays
something that is not of its queue. Every other start of Downstairs switches the plug on
(GROUP-23).

- End-to-end: **possible with** a power control the lab can switch and can make refuse.
- Proven by:
  - `test_group_power_on.py::test_a_play_a_step_or_a_seek_on_a_group_that_plays_switches_no_member_on`
  - `test_group_power_on.py::test_a_restart_for_a_changed_setting_switches_no_member_on`
  - `test_group_power_on.py::test_a_restart_for_changed_dsp_settings_switches_no_member_on`

### GROUP-45 · A play on a speaker that a group took meanwhile switches no member on

Downstairs, a universal group of Kitchen and Den, plays on Kitchen while Den's plug is off. Office
is set to send what is played on it to its group. The user plays the queue of Office, and its
music takes a while to load. Meanwhile Office is added to Downstairs, so the play now goes to
Downstairs. It can not wait for the lock of Downstairs while it holds Office, so it fails with a
busy error at once: Den's plug stays off, and Office is added to Downstairs and plays along.

- End-to-end: **no**: it needs a group that takes a player within the moment in which that
  player loads its music.
- Proven by: `test_group_power_on.py::test_a_play_on_a_speaker_that_a_group_took_meanwhile_switches_no_member_on`

### GROUP-53 · Adding to the queue of a switched-off speaker does not switch it on

The user's default for tracks is to add them, or to play them next. A client plays a track
without naming an option, on Den, a speaker switched off at its plug, or on Downstairs, a group
with Den as a member. The track is only added: Den's plug stays off, the request does not wait,
and nothing plays. With the default to play, the same request switches Den's plug on and waits
for the device, as any start does.

- End-to-end: **possible with** a power control the lab can switch, and a core setting for the
  default enqueue option of tracks.
- Proven by:
  - `test_group_power_on.py::test_media_that_is_only_added_by_default_switches_nothing_on`
  - `test_group_power_on.py::test_media_that_plays_by_default_switches_its_power_control_on`

### GROUP-54 · BBC Sounds' seek back to the live edge switches no member on

The user starts a BBC Sounds programme that is on air at a point past the live edge, on
Downstairs, a group with Den, a speaker switched off at its plug, as a member. BBC Sounds seeks
the queue back to where the stream really starts. That seek is no start of the group: Den's plug
is not switched on, and nothing waits for Den.

- End-to-end: **no**: it needs BBC Sounds' own stream of a live programme, which the lab does not
  serve.
- Proven by: `tests/providers/bbc_sounds/test_live_rewind.py::test_the_seek_back_to_the_live_edge_switches_no_member_of_a_group_on`

### GROUP-55 · MusicCast's own step to the next item switches no member on

Downstairs, a group with Den, a speaker switched off at its plug, plays the queue of Office, a
MusicCast speaker. Office reads idle at the end of a track, and MusicCast steps its queue to the
next item by itself. That step is no start of the group: Den's plug is not switched on, and
nothing waits for Den.

- End-to-end: **no**: it needs MusicCast's own player, which the lab does not run.
- Proven by: `tests/providers/musiccast/test_player.py::test_end_of_track_advance_switches_no_member_of_a_group_on`

### GROUP-36 · A user without access to a group can not have its members switched on

Den's plug is switched off. A user who may use Kitchen only sends Downstairs, or its queue, a
play, a resume, a play of an item or of media, or a power on. Each is refused, as any command on
a player the user may not use, and Den's plug stays off. So is a play on Office that goes to
Downstairs (GROUP-39), sent by a user who may use Office only.

- End-to-end: **possible with** a power control the lab can switch and a user limited to one
  player.
- Proven by:
  - `test_group_power_on.py::test_a_user_without_access_to_a_group_switches_no_member_on`
  - `test_group_power_on.py::test_a_user_without_access_to_the_group_of_a_member_switches_no_member_on`

### GROUP-32 · The idle power off of a member follows what its group did with it

Den has an idle power off of one minute and its plug is switched off. The user plays Downstairs:
it starts as soon as Den has started up, so Den plays and is not powered off. Neither is a
member that has started up while the play waits more than a minute for another one, which needs
two minutes. When the user stops Downstairs while it still waits for Den, Den's plug stays on
and Den starts up idle: a minute later Den is powered off, as any idle player is.

- End-to-end: **possible with** a power control the lab can switch, which stops and starts the
  container of a virtual player.
- Proven by:
  - `test_group_power_on.py::test_a_member_that_waited_for_its_group_is_not_powered_off_as_idle`
  - `test_group_power_on.py::test_a_member_that_is_back_early_is_not_powered_off_while_its_group_waits`
  - `test_group_power_on.py::test_a_member_its_group_never_started_is_powered_off_as_idle`

### GROUP-58 · A group player on a power control has no start-up time

Downstairs, a sync group or a universal group, is on a smart plug that is switched off. Its
settings do not offer to say that the plug cuts its power, and such a setting stored for it all
the same changes nothing: Downstairs is available and powered off, and a power on switches the
plug on and returns at once.

- End-to-end: **possible with** a power control the lab can switch, selected for a group player.
- Proven by: `test_power_control.py::test_a_group_player_on_a_power_control_has_no_startup_time`

## Announcements to a group

These scenarios say what a group does while one of its players plays an announcement.

### GROUP-70 · An announcement to a player that leads others plays on that player alone

Kitchen leads Office and plays. An announcement to Kitchen stops the group and takes Office off
Kitchen, so only Kitchen plays the clip. Office joins Kitchen again after it, and the group plays
on, on both.

- End-to-end: **possible with** two speakers that group on their own protocol and do not announce
  natively, and a client that sends an announcement.
- Proven by: `test_announcements.py::test_an_announcement_to_a_leader_plays_on_the_leader_alone`

### GROUP-74 · An announcement to a member of a fixed group lets the group play on without it

Downstairs is a group with a fixed member list, Kitchen, Office and Den, and plays: a sync group led
by Kitchen, or a universal group. An announcement to Office takes Office out of the playback of
Downstairs for the clip, while Kitchen and Den play on. Office returns to Downstairs after the clip,
also when the clip fails. Downstairs plays all along.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and a client that sends an announcement.
- Proven by:
  - `test_announcements.py::test_an_announcement_to_a_member_of_a_fixed_group_leaves_the_group_playing`
  - `test_announcements.py::test_a_member_of_a_fixed_group_returns_to_it_after_an_announcement_that_failed`

### GROUP-113 · An announcement to a member of a universal group whose members can change plays on that member alone

Downstairs is a universal group of Kitchen, Office and Den whose members can change, and plays. An
announcement to Office takes Office out of Downstairs for the clip, while Kitchen and Den play on.
Office is a member of Downstairs again after the clip, also when the clip fails, and plays along at
the next start of Downstairs too.

- End-to-end: **possible with** three speakers that do not announce natively, and a client that
  sends an announcement.
- Proven by: `test_universal_group_members.py::test_a_member_returns_to_its_universal_group_after_an_announcement`

### GROUP-76 · A universal group stops for an announcement to the only member that plays it

Downstairs, a universal group of Kitchen and Office with a fixed member list, plays, but Kitchen was
stopped on the speaker itself, so only Office plays it. Downstairs can not play on without Office:
an announcement to Office stops Downstairs for the clip, and Downstairs plays again afterwards, on
Kitchen and Office.

- End-to-end: **possible with** two speakers that do not announce natively, one of them stopped in
  its own app, and a client that sends an announcement.
- Proven by:
  `test_announcements.py::test_a_universal_group_stops_for_an_announcement_to_its_only_member_that_plays`

### GROUP-99 · Music that a member plays itself continues after an announcement to its idle group

Downstairs, a sync group or a universal group of Kitchen and Office, plays nothing, while Kitchen,
Office or each of them plays its own music. An announcement to Downstairs stops that music, plays on
both, and the music then continues where it was, also when the clip fails. A sleep timer stays set.
A member that played nothing stays idle.

- End-to-end: **possible with** two speakers that do not announce natively, and a client that sends
  an announcement.
- Proven by:
  - `test_announcements.py::test_the_members_of_an_idle_group_play_their_own_music_on_after_its_announcement`
  - `test_announcements.py::test_the_members_of_an_idle_group_play_on_after_its_announcement_failed`

### GROUP-100 · Members of an idle group stay grouped as they were after its announcement

Downstairs, a sync group or a universal group of Kitchen and Office, plays nothing. Kitchen and
Office were grouped by hand and play, or Office plays with Den, which is not in Downstairs. After an
announcement to Downstairs they play on in the same group. Den plays all along: only Office leaves it
for the clip.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and a client that sends an announcement.
- Proven by: `test_announcements.py::test_a_member_of_an_idle_group_plays_on_with_the_player_it_was_grouped_with`

### GROUP-101 · A member of an idle group returns to its own source after its announcement

Office, a member of the idle group Downstairs, plays Spotify Connect or the TV that is connected to
it. After an announcement to Downstairs, Spotify Connect plays on on Office, or Office is back on its
TV input.

- End-to-end: **possible with** a speaker that has an input and does not announce natively, a Spotify
  account, and a client that sends an announcement.
- Proven by: `test_announcements.py::test_a_member_of_an_idle_group_returns_to_its_source_after_the_announcement`

### GROUP-102 · A user without access to a member leaves its own music playing after an announcement

A user has access to the idle group Downstairs, but not to its members Kitchen and Office. Kitchen
plays its own music and Office plays with Den. After an announcement of that user to Downstairs,
Kitchen plays on and Office is grouped with Den again.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and a user with access to the group alone.
- Proven by: `test_announcements.py::test_the_music_of_a_member_plays_on_after_an_announcement_of_a_user_without_access_to_it`

### GROUP-103 · A member of two groups returns to the one that plays after an announcement to the other

Office is a member of Downstairs, which plays nothing, and of Upstairs, a sync group that plays and
is led by Den. Office leaves Upstairs for an announcement to Downstairs and joins it again after it.
Upstairs plays all along, and takes no other command while Office leaves it or joins it.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and a client that sends an announcement.
- Proven by: `test_announcements.py::test_a_member_of_two_groups_returns_to_the_one_that_plays_after_the_announcement`

### GROUP-104 · A member of an idle Google Cast group plays on after its announcement

Everywhere, a Google Cast group of Kitchen and Office, is switched off, while Office plays its own
music or Spotify Connect. An announcement to Everywhere switches it on, and it holds its members
until it reports that it is off again. Office then plays on, and Everywhere stays off.

- End-to-end: **possible with** two Google Cast speakers in a Cast group, a Spotify account, and a
  client that sends an announcement.
- Proven by: `test_announcements.py::test_a_member_of_an_idle_cast_group_plays_on_after_its_announcement`

### GROUP-105 · A group plays on as a whole after an announcement to an idle group of its members

Kitchen and Office are the members of Downstairs, which plays nothing. They also play in Upstairs, a
sync group or a universal group, alone or with Den. An announcement to Downstairs takes all members of
Upstairs, or the one that leads it. Upstairs then plays on where it was, on all of its members. It
also plays on when it is a universal group whose third member was stopped on the speaker itself.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and a client that sends an announcement.
- Proven by:
  - `test_announcements.py::test_a_group_plays_on_as_a_whole_after_an_announcement_to_another_group_of_its_members`
  - `test_announcements.py::test_a_group_plays_on_after_an_announcement_to_the_members_of_it_that_still_play`

### GROUP-106 · Announcements to two groups that share a member play after each other

Office is a member of Downstairs, with Kitchen, and of Upstairs, with Den. Upstairs plays, or Office
plays its own music, or nothing plays. An announcement is sent to one of the groups, and at the same
time or a second later to the other. Office plays both in full, one after the other, and what played
before then plays on.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and an automation that announces to two groups.
- Proven by: `test_announcements.py::test_announcements_to_two_groups_that_share_a_member_play_after_each_other`

### GROUP-107 · A group stopped during an announcement to another group of its member stays stopped

Upstairs, a group of Office and Den, plays. While an announcement plays on the idle group Downstairs,
of which Office is a member too, Upstairs is stopped. It does not play on after the announcement.

- End-to-end: **possible with** three speakers that group on their own protocol and do not announce
  natively, and a client that sends an announcement.
- Proven by: `test_announcements.py::test_a_group_that_is_stopped_during_the_clip_that_interrupts_it_stays_stopped`

## Multi-channel players in a group

In these scenarios Kitchen is a multi-channel player of Sendspin speakers, which plays in a
group as one player.

### GROUP-62 · A multi-channel player plays in a sync group like any player

Kitchen is a multi-channel player of two Sendspin speakers, a left and a right one. Downstairs, a
sync group of Kitchen and the Sendspin player Den, plays. Kitchen and Den play in one Sendspin
group on the leader of Downstairs, the speakers of Kitchen with them. No player of the group lists
a speaker of Kitchen: they are part of Kitchen.

- End-to-end: **possible with** two virtual Sendspin speakers combined into Kitchen in the lab, and
  the left and right channel checked in the captured audio.
- Proven by: `tests/providers/sendspin/test_multi_channel.py::test_a_set_plays_in_a_sync_group`

### GROUP-63 · A multi-channel player plays in a universal group like any player

Everywhere, a universal group of the multi-channel player Kitchen and the Sendspin player Den,
plays. Kitchen plays the stream of Everywhere as any member does, and its speakers play it with it.

- End-to-end: **possible with** two virtual Sendspin speakers combined into Kitchen in the lab, and
  the left and right channel checked in the captured audio.
- Proven by: `tests/providers/sendspin/test_multi_channel.py::test_a_set_plays_in_a_universal_group`

### GROUP-64 · A multi-channel player with a subwoofer splits the bass only between its own speakers

Kitchen, a multi-channel player of a left and a right Sendspin speaker and a subwoofer, leads the
Sendspin player Den. The subwoofer of Kitchen plays the bass and its other speakers leave it to the
subwoofer, while Den plays the full range as it does on its own.

- End-to-end: **possible with** three virtual Sendspin speakers combined into Kitchen and a fourth
  as Den in the lab, and the bass checked in the captured audio of each.
- Proven by: `tests/providers/sendspin/test_multi_channel.py::test_a_set_with_a_subwoofer_splits_the_bass_only_between_its_own_speakers`

## A 5.1 or 7.1 stream and the members of its player

In these scenarios the output channels of Kitchen are set to 5.1, which its protocol lists, and
Office plays stereo. A stream that Kitchen starts is 5.1 while it plays alone, and stereo while
it leads another speaker or plays along with one. A stream that plays keeps the layout it
started with. DSP is off on every speaker: a speaker with DSP that can not apply it to a group
restarts its playback when its first member joins or its last one leaves, and that start has
the layout the speakers give by then.

### GROUP-93 · A speaker that plays alone gets its 5.1 or 7.1 stream

Kitchen plays a 5.1 track alone, each channel on its own speaker, and a 7.1 track the same way
once its output channels are set to 7.1. A stereo track in the same queue plays on its front
pair.

- End-to-end: **possible with** a player whose protocol lists 5.1 and 7.1, and the channels
  checked in the captured audio.
- Proven by:
  - `tests/integration/test_multi_channel_members.py::test_a_player_that_plays_alone_gets_its_layout`
  - `tests/integration/test_multi_channel_members.py::test_a_stereo_track_plays_on_the_front_pair_of_a_wide_stream`

### GROUP-94 · A speaker that joins or leaves changes the layout of the next start, not of what plays

Kitchen plays a 5.1 track alone when Office joins it. Kitchen gets the one grouping command and
nothing else: its stream and its playback session stay the ones it had. A track that is started
on Kitchen now plays as a stereo stream. Office leaves, again with one grouping command, and a
track started after that plays in 5.1. A seek and a next track by command start the same way:
in stereo while Office plays along, in 5.1 once it left.

- End-to-end: **possible with** a player whose protocol lists 5.1 and a second player it groups
  with, and the channels checked in the captured audio.
- Proven by:
  - `tests/integration/test_multi_channel_members.py::test_a_change_of_members_leaves_the_stream_alone_and_the_next_start_follows_it`
  - `tests/integration/test_multi_channel_members.py::test_a_seek_and_a_next_by_command_start_in_the_layout_the_members_give`

### GROUP-95 · A continuous stream plays on in its layout after a speaker joined or left

Kitchen plays its queue as one continuous 5.1 stream when Office joins. The stream plays on in
5.1 into the next track, which fills its front pair, folded to stereo. A Kitchen that leads
Office plays a stereo stream, and that stays stereo into the next track after Office left.

- End-to-end: **possible with** a player whose protocol lists 5.1 and a second player it groups
  with, and the channels checked in the captured audio.
- Proven by:
  `tests/integration/test_multi_channel_members.py::test_a_continuous_stream_keeps_its_layout_into_the_next_item`

### GROUP-96 · A next track taken ahead of time starts in the layout the speakers give by then

Kitchen takes its next track ahead of time and plays a 5.1 track when Office joins. The track
plays to its end in 5.1 and the next one starts as a stereo stream. After Office left a Kitchen
that played stereo, the next track starts in 5.1. The two tracks play gapless, also in a queue
that crossfades: the end of the first one and the start of the next one are not mixed. Two
tracks in one layout crossfade: both in 5.1 while Kitchen plays alone, both in stereo while it
leads Office.

- End-to-end: **possible with** a player whose protocol lists 5.1 and takes its next track
  ahead of time, a second player it groups with, and the channels checked in the captured audio.
- Proven by:
  - `tests/integration/test_multi_channel_members.py::test_a_next_track_taken_ahead_of_time_starts_in_the_layout_the_members_give`
  - `tests/integration/test_multi_channel_members.py::test_two_tracks_of_the_same_width_crossfade`

### GROUP-97 · A speaker that plays stereo only is not affected by its members

Office, whose protocol lists stereo only, plays stereo alone, while Den plays along and after
Den left, also with its output channels set to 5.1. It gets the one grouping command for each
change and nothing else.

- End-to-end: **yes**
- Proven by:
  `tests/integration/test_multi_channel_members.py::test_a_player_that_lists_no_wide_format_plays_stereo_whatever_its_members`

## Where playback goes

A player plays through one of its outputs, and what the device plays by itself is steered
through the protocol that plays it. These scenarios show which output plays and where a
transport command goes.

### OUTPUT-1 · A player plays through the output the user prefers, else through its own

The Kitchen speaker has its own protocol and an AirPlay receiver: it plays through its own
protocol. Once the user prefers the AirPlay receiver as its output, it plays through that, and
names it as its active output. A LinkPlay device, which is controlled without an audio path of
its own, plays through its DLNA renderer, the output LinkPlay prefers, and not through its
AirPlay receiver, which otherwise ranks higher.

- End-to-end: **possible with** a host that runs a native player and an AirPlay receiver, such as
  Squeezelite and shairport-sync; for the LinkPlay part, a LinkPlay device that is no WiiM, with
  its DLNA renderer and an AirPlay receiver.
- Proven by:
  - `test_outputs.py::test_playback_goes_to_the_output_the_user_prefers`
  - `tests/providers/wiim/test_linkplay_control.py::test_playback_goes_to_dlna_before_a_higher_priority_output`

### OUTPUT-2 · Transport commands follow the app that plays on the device

A Spotify Connect session plays on the DLNA renderer of a LinkPlay device. The player names
Spotify as its source, shows the renderer as its active protocol and offers next and previous.
Pause, play and next reach the renderer, in that order, and the player shows paused after the
pause.

- End-to-end: **possible with** a LinkPlay device that is no WiiM (the server controls a WiiM
  through its own protocol), with its DLNA renderer and a Spotify Connect session started on it.
- Proven by: `tests/providers/wiim/test_linkplay_control.py::test_transport_commands_reach_an_app_playing_on_the_renderer`

### OUTPUT-3 · A player that plays nothing keeps no output for a group it no longer has

Lounge leads Study over AirPlay and the user stops the group: Lounge keeps its AirPlay receiver
as its output, for the group. Once the user takes Study out, neither of them names its AirPlay
receiver as its output. Study, a WiiM speaker, plays along with the Sendspin speaker Den on its
Sendspin client; once it leaves Den's group, it no longer names that client as its output. Volume
and mute of both go to their own protocol.

- End-to-end: **possible with** two virtual players of different kinds that each also run an
  AirPlay receiver on their host, and a WiiM speaker with a Sendspin bridge next to a Sendspin
  speaker.
- Proven by:
  - `test_outputs.py::test_a_stopped_leader_lets_go_of_its_output_once_its_group_ended`
  - `test_outputs.py::test_a_member_lets_go_of_the_output_it_played_its_group_on_once_it_left`

### OUTPUT-4 · A player that plays through another player pauses and stops that player

The room Patio plays through the player of an amplifier: its provider passes on what the room is
told, with the functions the player controller has for that. A pause, a play and a stop of Patio
each reach the amplifier once, and both players show paused, playing and idle after them. An
amplifier that can not pause is stopped once for a pause: both show idle, and a play of Patio
starts its track on the amplifier again. A pause or a stop that is passed on to an amplifier that
is switched off does nothing, and is no error. The two can be stopped at the same time.

During an announcement on the amplifier a pause of Patio is refused, and the track of Patio plays on
after it. A stop of Patio or of the amplifier comes after an announcement on either of the two, or on
an idle group with the amplifier, and the track does not play on. Announcements to both at once play
after each other, and the track plays on after them.

- End-to-end: **possible with** a community provider whose players play through another player,
  such as Audioflow, and its device.
- Proven by:
  - `test_through_another_player.py::test_a_room_pauses_and_stops_the_amplifier_it_plays_through`
  - `test_through_another_player.py::test_a_pause_of_a_room_stops_an_amplifier_that_can_not_pause`
  - `test_through_another_player.py::test_a_room_whose_amplifier_is_switched_off_has_nothing_to_stop`
  - `test_through_another_player.py::test_a_room_and_its_amplifier_can_be_stopped_at_the_same_time`
  - `test_through_another_player.py::test_a_pause_of_a_room_is_refused_while_its_amplifier_makes_an_announcement`
  - `test_through_another_player.py::test_a_stop_of_a_room_or_its_amplifier_comes_after_an_announcement_on_either`
  - `test_through_another_player.py::test_a_stop_of_a_room_comes_after_an_announcement_to_a_group_with_its_amplifier`
  - `test_through_another_player.py::test_a_stop_of_an_amplifier_comes_after_an_announcement_to_its_group`
  - `test_through_another_player.py::test_announcements_to_a_room_and_its_amplifier_play_after_each_other`

### OUTPUT-5 · A player leaves the player it played through alone once that joined a group

Patio plays through the player of an amplifier, which then plays along with the Living speaker,
or in a sync group or a universal group. A pause or a stop of Patio reaches neither the amplifier
nor Living: the group plays on, and Patio shows idle.

- End-to-end: **possible with** a community provider whose players play through another player,
  such as Audioflow, and its device, and a speaker that can group with that other player.
- Proven by: `test_through_another_player.py::test_a_room_leaves_an_amplifier_that_joined_a_group_alone`

## Volume

The level and mute of a player are its own. By default its own protocol controls them while it can
be reached, also while another output renders. With "Follow protocol" selected as the volume and
mute control, a volume or mute command goes to the output that renders, else to the own protocol,
and an output that takes over gets the player's level first. The examples use the Kitchen speaker
with its own protocol at level 30 and its AirPlay receiver at level 80.

### VOLUME-9 · A DLNA output can control volume only if the player has no volume control of its own

Living's SoundTouch controls its own volume. The server rejects an API request to select its
DLNA output as the volume control. On a player without native volume control, the user can
enable a DLNA output that supports volume and select it as the volume control in the same save.

- End-to-end: **possible with** two players with DLNA outputs, one with native volume control
  and one without.
- Proven by:
  - `tests/scenarios/test_player_control_choices.py::test_a_player_with_native_volume_takes_no_dlna_volume_control`
  - `tests/scenarios/test_player_control_choices.py::test_an_output_switched_on_takes_the_volume_control_in_the_same_save`

### VOLUME-8 · By default the own protocol keeps the volume and mute while another output renders

The user prefers the AirPlay receiver as Kitchen's output and plays, with no volume or mute
control selected. The receiver gets no level or mute, and the player shows level 30. Volume and
mute commands go to the own protocol. A level the own protocol reports moves the player's level;
one the receiver reports does not. A LinkPlay device, which is controlled without an audio path
of its own, keeps its volume and mute on that control in the same way while its DLNA renderer
plays.

- End-to-end: **possible with** a host that runs a native player and an AirPlay receiver at
  different levels, such as Squeezelite and shairport-sync; for the LinkPlay part, a LinkPlay
  device that is no WiiM, with its DLNA renderer.
- Proven by:
  - `tests/controllers/players/test_routing.py::test_audio_protocol_that_takes_over_gets_no_level_while_the_native_owns_it`
  - `tests/controllers/players/test_routing.py::test_volume_goes_to_the_native_protocol_while_an_audio_protocol_plays`
  - `tests/providers/wiim/test_linkplay_control.py::test_volume_and_mute_go_to_the_linkplay_control_while_the_renderer_plays`

### VOLUME-1 · With "Follow protocol" selected, an output that takes over gets the player's level before it plays

The user selects "Follow protocol" as Kitchen's volume and mute control, prefers the AirPlay
receiver as its output and plays. The receiver gets level 30 once, before the media, and the player
never shows 80. When Kitchen and Hall, both on "Follow protocol", group over AirPlay, each receiver
gets the level and mute of its own player.

- End-to-end: **possible with** a host that runs a native player and an AirPlay receiver at
  different levels, such as Squeezelite and shairport-sync.
- Proven by:
  - `tests/controllers/players/test_routing.py::test_audio_protocol_that_takes_over_gets_the_level_of_the_player_first`
  - `tests/controllers/players/test_routing.py::test_players_grouped_through_an_audio_protocol_hand_it_their_level_and_mute`

### VOLUME-2 · With "Follow protocol" selected, volume goes to the output that renders, and only it reports back

While Kitchen plays through its AirPlay receiver with "Follow protocol" selected, a volume command
goes to the receiver, not to the own protocol. A level the idle own protocol reports does not move
the player's level; one the receiver reports does. While nothing else renders, a volume command goes
to the own protocol.

- End-to-end: **possible with** the setup of VOLUME-1.
- Proven by:
  - `tests/controllers/players/test_routing.py::test_volume_goes_to_the_output_that_renders_and_only_it_reports_back`
  - `tests/controllers/players/test_routing.py::test_native_protocol_owns_the_volume_while_nothing_else_renders`

### VOLUME-3 · A player whose own protocol can not be reached keeps its level, or a lower one

Kitchen's own protocol can no longer be reached. The player stays available, controlled through
its AirPlay receiver, and keeps level 30 and its mute, whatever takes the control meanwhile. Only
a lower level that the output reports, as a device turned down at its buttons does, is taken
over: the player shows it and plays at it. Nothing is sent to the receiver until it plays: then
it gets the player's level first, and never a level above what the device was left at. Volume and
mute commands go to the receiver. Once the own protocol can be reached again, it has the controls
back at its own level, and gets no command.

- End-to-end: **possible with** a native player whose control connection the lab can cut while
  its AirPlay receiver stays up.
- Proven by:
  - `tests/controllers/players/test_routing.py::test_native_protocol_that_can_not_be_reached_leaves_the_controls_to_the_others`
  - `tests/controllers/players/test_routing.py::test_audio_protocol_that_takes_over_from_an_unreachable_native_gets_the_level_to_play`
  - `tests/controllers/players/test_routing.py::test_level_the_player_had_is_kept_while_its_native_can_not_be_reached`
  - `tests/controllers/players/test_routing.py::test_output_that_takes_over_is_never_made_louder_than_the_device_was_left`
  - `tests/controllers/players/test_routing.py::test_native_that_can_be_reached_again_takes_the_controls_back_at_its_own_level`

### VOLUME-4 · A device shows the level it reported before its protocol was attached

A Sendspin voice device connects after a restart and reports level 28, unmuted, while its provider
still sets it up. From the moment its player has it, the player shows level 28 and unmuted, and a
volume command reaches the device; the level it reports back shows. A level it reports while its
protocol waits for its player (for its identity, or for the protocol a bridge rides on), or while
its protocol is detached to be attached again, shows once the protocol is attached.

- End-to-end: **possible with** a Sendspin client of the lab that reports its volume right after
  its hello, checked after a restart of the server.
- Proven by:
  - `tests/providers/sendspin/test_reported_volume.py::test_a_device_shows_the_volume_it_reported_before_its_protocol_was_attached`
  - `tests/providers/sendspin/test_reported_volume.py::test_a_volume_report_while_the_protocol_is_held_shows_once_it_is_bound`
  - `tests/providers/sendspin/test_reported_volume.py::test_a_protocol_attached_again_shows_the_level_reported_while_it_was_detached`

### VOLUME-5 · A device keeps the level it reported when a second connection of it takes over

A Sendspin voice device reports level 28, unmuted, on its first connection, and a second
connection of it replaces the first before its player has it, without reporting its state again.
The player shows level 28 and unmuted. Once the device reports its state on the new connection,
a volume command reaches it.

- End-to-end: **possible with** a Sendspin client of the lab that opens a second connection right
  after its first one, checked after a restart of the server.
- Proven by: `tests/providers/sendspin/test_reported_volume.py::test_a_device_keeps_its_reported_volume_when_a_second_connection_replaces_the_first`

### VOLUME-6 · A speaker or a multi-channel player that leads a group counts its own level

Living, a single speaker or a multi-channel player at level 60, leads a group with Office at level
30. The group volume is 60, the level of the loudest member with Living included. A step up of
the group volume turns both up and keeps their balance: Living to 63, Office to 35. A group player
has no level of its own; only its members count. A LinkPlay device that leads a native LinkPlay
group counts its own level the same way, and each device of the group gets its level on its own
LinkPlay control.

- End-to-end: **possible with** two players of one make that group, one of them a set of speakers;
  for the LinkPlay part, two LinkPlay devices that are no WiiM, grouped natively.
- Proven by:
  - `test_grouping.py::test_a_leader_counts_its_own_level_in_the_group_volume`
  - `tests/providers/wiim/test_linkplay_control.py::test_group_volume_reaches_each_device_of_a_native_linkplay_group`

### VOLUME-7 · An output that plays nothing leaves volume and mute to the own protocol

Lounge and Study have "Follow protocol" selected as their volume and mute control. Lounge leads
Study over AirPlay and the user stops the group. Lounge's AirPlay receiver stays its output for the
group, but plays nothing, and an AirPlay receiver only takes a volume command while it streams. A
volume or mute command goes to Lounge's own protocol, and the receiver gets none. The user turns
Study down and mutes it meanwhile, which reaches Study's own protocol; when the group plays again,
Study's receiver gets that level and mute before the music starts.

- End-to-end: **possible with** two virtual players of different kinds that each also run an
  AirPlay receiver on their host.
- Proven by:
  - `test_outputs.py::test_a_stopped_leader_takes_volume_on_its_own_protocol_while_it_keeps_its_group`
  - `test_outputs.py::test_a_member_plays_again_at_the_level_it_got_while_its_group_was_stopped`

### VOLUME-10 · A live source on a group follows the group volume when one member changes

Spotify Connect plays on a sync group of Kitchen at level 60 and Office at 50. Office is turned up
to 80, by a command or on the speaker itself: the group volume becomes 80 and Spotify Connect is
told so. Turned down to 40 instead, Office leaves the group volume at 60 and nothing is told. When
the group is set to 30 and Office is slow to follow, the group is at 50 for a moment, but Spotify
Connect is only told 30.

- End-to-end: **possible with** a Spotify Connect session in the lab that syncs the app volume.
- Proven by:
  - `test_live_source_volume.py::test_a_live_source_is_told_the_group_volume_after_a_member_changed`
  - `test_live_source_volume.py::test_a_live_source_is_not_told_a_level_in_between`

## A pause, a stop and the end of a queue

A queue whose player plays its last item out is taken for ended 5 s later: it is parked on its
last item and a play starts it over. A pause or a stop is not that end: the queue keeps its
place, also when the pause stops the player. In the examples the Kitchen speaker is a Sendspin
speaker without a pause of its own, so a pause stops it, and it has the whole last track of its
queue in its buffer.

### PAUSE-10 · A queue that played out is taken for ended

The Kitchen speaker plays the last track of its queue out, as one flow stream or track by
track. The queue is taken for ended 5 s later, also when a stop arrives in those 5 s. A queue
that was started from a dynamic playlist plays the track that playlist hands back instead. A
sleep timer that stops the speaker at the end of the last track ends the queue at once.

- End-to-end: **possible with** a check of the lab that lets a queue play out and reads it 6 s
  later.
- Proven by:
  - `test_stopped_queue.py::test_a_queue_that_played_out_is_taken_for_ended`
  - `test_stopped_queue.py::test_a_queue_that_played_out_is_refilled_from_its_dynamic_source`
  - `test_stopped_queue.py::test_a_queue_stopped_by_its_sleep_timer_at_the_end_is_taken_for_ended`

### PAUSE-24 · A sleep timer to the end of a track stops a speaker before the next track it holds

The Kitchen speaker, which takes its next track ahead of time, plays a track of its queue and
holds the track after it. A sleep timer to the end of the track is set 5 s in. The speaker is
stopped just before the end of the track, so it never starts the next one. The queue waits on
that next track at its start and the sleep timer is ended.

- End-to-end: **possible with** a check of the lab on a player that takes its next track ahead of
  time (a DLNA renderer) that sets the timer and reads the queue after the track end.
- Proven by:
  `test_stopped_queue.py::test_a_sleep_timer_stops_a_speaker_before_it_plays_the_track_it_holds`

### PAUSE-6 · A stop is not the end of a queue

The Kitchen speaker is stopped 5 s into the last track of its queue, or paused there and stopped
a second later. The queue is idle on that track at 5 s. It still is 5 s later and a minute
later, and a resume plays the track on from 5 s. The same goes for a speaker with a pause of its
own.

- End-to-end: **possible with** a check of the lab that stops a player in flow mode on the last
  track of its queue and reads the queue 6 s later.
- Proven by: `test_stopped_queue.py::test_a_stop_is_not_the_end_of_its_queue`

### PAUSE-7 · A stop starts no new music from a dynamic source

The queue of the Kitchen speaker was started from a dynamic playlist and plays its last track.
It is stopped 5 s in. The playlist is not asked for more tracks, and the speaker stays stopped.

- End-to-end: **possible with** a dynamic playlist in the lab, on a player in flow mode that is
  stopped on the last track of its queue.
- Proven by: `test_stopped_queue.py::test_a_stop_does_not_refill_a_queue_from_its_dynamic_source`

### PAUSE-3 · A queue paused through the server or at its speaker is stopped at the pause timeout and not ended

A speaker with a pause of its own plays its queue and is paused 5 s in.

| The speaker | After the pause timeout of 30 s |
|---|---|
| is paused through the server, in the last track of its queue, and stays paused | The server stops it, once. The queue is idle on that track at 5 s, and a resume plays the track on from there. |
| is paused at the device itself, by its own app or a remote | The server stops it, and a resume plays the track on from where it was paused. |
| is paused through the server, plays on at the device and is paused there later | The server stops it, and a resume plays the track on from where it was paused at the device. |
| is paused at the device, and its queue plays on there within the pause timeout | It is not stopped. |
| is taken over, before or during the pause, by another source, such as Spotify, that is paused there | The source is not stopped. |

- End-to-end: **possible with** a player of the lab that has a pause of its own, paused for longer
  than the pause timeout: one that plays in flow mode for a pause through the server, one that can
  be paused at the device for a pause there.
- Proven by:
  - `test_paused_queue.py::test_a_paused_queue_that_is_stopped_at_the_pause_timeout_is_not_ended`
  - `test_paused_queue.py::test_a_pause_command_is_watched_once`
  - `test_paused_queue.py::test_a_pause_at_the_speaker_stops_its_queue_at_the_pause_timeout`
  - `test_paused_queue.py::test_a_queue_stopped_after_a_pause_at_the_speaker_resumes_from_that_pause`
  - `test_paused_queue.py::test_a_queue_played_on_at_the_speaker_within_the_pause_timeout_is_not_stopped`
  - `test_paused_queue.py::test_another_source_paused_at_the_speaker_is_not_stopped`
  - `test_paused_queue.py::test_a_source_that_takes_over_a_paused_speaker_is_not_stopped`

### PAUSE-5 · A queue whose pause failed still ends when it played out

A speaker refuses a pause 5 s into the last track of its queue, so the pause fails and the queue
plays on. Once the track has played to its end, the queue is taken for ended after 5 s. The
same goes for a stop that the speaker refuses. A paused queue whose stop or play is refused
stays paused: it is not taken for ended when its speaker stops later.

- End-to-end: **no**: it needs a device that refuses a pause, a stop or a play.
- Proven by:
  - `test_paused_queue.py::test_a_queue_whose_pause_failed_still_ends_when_it_played_out`
  - `test_stopped_queue.py::test_a_queue_whose_stop_failed_still_ends_when_it_played_out`
  - `test_stopped_queue.py::test_a_stop_that_fails_leaves_a_paused_queue_paused`
  - `test_stopped_queue.py::test_a_play_that_fails_leaves_a_paused_queue_paused`

### PAUSE-11 · A queue that plays again after a pause or a stop still ends

The Kitchen speaker takes a stop 5 s into the last track of its queue, and has not reported that
it stopped when a play of that track follows. The track plays. Once it has played to its end,
the queue is taken for ended after 5 s. So is the queue of a speaker with a pause of its own
that is paused and plays on a second later, or at once: before its queue, which follows the
speaker with a short delay, read paused.

- End-to-end: **no**: it needs a play within the moment in which a device has not reported its
  stop yet.
- Proven by:
  - `test_stopped_queue.py::test_a_queue_stopped_and_started_at_once_still_ends_when_it_played_out`
  - `test_stopped_queue.py::test_a_queue_that_plays_on_after_a_pause_still_ends_when_it_played_out`

### PAUSE-4 · A play that starts as an ended queue is settled plays

The Kitchen speaker has played its queue to the end. Half a second before the queue is taken for
ended, a resume, a play of another track or a play of the first item starts, and its music
source takes a second to deliver audio. The play starts the speaker once, as soon as the audio
is there, and the queue is not taken for ended. A play that still looks up its music at that
moment plays as well, and no client sees the queue as ended in between.

- End-to-end: **no**: it needs a play that starts within the few milliseconds in which the
  server takes the queue for ended.
- Proven by:
  - `test_paused_queue.py::test_a_play_that_starts_as_an_ended_queue_is_settled_plays`
  - `test_stopped_queue.py::test_a_play_that_looks_up_its_music_as_the_queue_would_end_plays`

### PAUSE-9 · A play on a speaker that is slow to start is not ended for the playback before

The Kitchen speaker has played its queue to the end. Half a second before the queue is taken
for ended, a resume, a play of another track or a play of the first item starts. The speaker
takes the stream and reports that it plays only 11 s later, or never. The play command is done
after the 5 s it waits for the speaker, as before. The queue is not taken for ended and keeps
the audio it prepared, and it plays once the speaker reports that it does. The same goes for a
play of another track 2 s before the last track of the queue ends, on a speaker that drops what
it played and is as slow to start.

- End-to-end: **no**: it needs a device that takes more than 5 s to start a stream, in the
  second in which the server takes its queue for ended.
- Proven by:
  - `test_stopped_queue.py::test_a_play_on_a_slow_speaker_keeps_its_audio_as_the_queue_would_end`
  - `test_stopped_queue.py::test_a_play_in_the_last_seconds_of_a_queue_keeps_its_audio_on_a_slow_speaker`

### PAUSE-8 · A queue halted in a new playback is not ended for the one before

The Kitchen speaker has played its queue to the end. Before the queue is taken for ended, its
first track is played again from 5 s and paused or stopped at once. The queue stays on that track
at 5 s: idle after the stop, and paused after the pause until the pause timeout, idle from then
on. The same goes for a queue whose dynamic playlist is being asked for more tracks at
that moment: whatever the playlist hands back, nothing is added to the queue and nothing starts.
And for a play that is stopped before the speaker reports that it plays: the queue is not taken
for ended, and a dynamic playlist is not asked for more tracks.

- End-to-end: **no**: it needs a play and a pause within the 5 s in which the server waits to
  take the queue for ended.
- Proven by:
  - `test_stopped_queue.py::test_a_queue_halted_in_a_new_playback_is_not_ended_for_the_one_before`
  - `test_stopped_queue.py::test_a_queue_paused_while_its_dynamic_source_is_fetched_stays_paused`
  - `test_stopped_queue.py::test_a_play_stopped_before_its_speaker_plays_is_not_ended_for_the_playback_before`

### PAUSE-12 · A queue whose content went is not one that was paused

The Kitchen speaker is paused 5 s into the last track of its queue. The queue is cleared, or
moved to the Hall speaker without playing it there. The queue of the Kitchen speaker is empty,
and the server no longer holds it for a queue that a command halted.

- End-to-end: **no**: a client sees no difference; the test reads the server's own record of the
  queue.
- Proven by: `test_stopped_queue.py::test_a_queue_whose_content_went_is_not_one_a_command_halted`

### PAUSE-25 · A track added to an emptied queue plays from its start

A speaker with a pause of its own is 5 s into a track of its queue: it plays, is paused or is
stopped. The queue is cleared, or moved to the Hall speaker without playing it there. A track is
added to the empty queue and played: it plays from its start, not from 5 s. The same goes when
the speaker takes a second to stop after the clear and reports its place in the cleared stream
meanwhile, when another command holds the speaker for a second as the queue is cleared, and for
an empty queue that a restart brings back with the position of a track it no longer holds.

- End-to-end: **possible with** a check of the lab that clears a queue 5 s into a track, adds a
  track to it and plays it.
- Proven by:
  - `test_stopped_queue.py::test_a_track_added_to_an_emptied_queue_plays_from_its_start`
  - `test_stopped_queue.py::test_a_track_added_to_a_queue_cleared_while_it_played_plays_from_its_start`
  - `test_stopped_queue.py::test_a_track_added_to_an_empty_queue_that_kept_a_position_plays_from_its_start`

### PAUSE-13 · A queue that played out on a speaker that stays busy keeps its place

The Kitchen speaker plays the last track of its queue out while a command holds the speaker,
and that command is still not done two minutes later. The server gives up waiting for it and
leaves the queue as it is: on its last track, not ended.

- End-to-end: **no**: it needs a command that hangs for two minutes.
- Proven by:
  `test_stopped_queue.py::test_a_queue_that_played_out_on_a_player_that_stays_busy_keeps_its_place`

### PAUSE-15 · A queue paused before an announcement plays on from its pause

A speaker with a pause of its own is paused 5 s into a track of its queue, and an announcement
plays on it. After the clip the speaker is idle, and so is its queue, at 5 s. Play starts the
track again from there: the speaker is not told to unpause a stream it no longer has.

- End-to-end: **possible with** a player of the lab that has a pause of its own and plays an
  announcement while paused.
- Proven by:
  `test_announcements.py::test_a_queue_paused_before_an_announcement_plays_on_from_its_pause`

### PAUSE-23 · A playing player stays playing through an announcement until its music is back

A speaker plays a track of its queue with a sleep timer to the end of the track, and an
announcement plays on it. The speaker takes a second and a half to start the music again after the
clip. The player and its queue stay playing all along: clients never see them go idle, not for the
clip and not while the music starts again, and the sleep timer stays set.

- End-to-end: **possible with** a player of the lab that plays an announcement while it plays a
  track of its queue.
- Proven by:
  `test_announcements.py::test_a_player_stays_playing_while_its_music_starts_again_after_an_announcement`

## A pause on a player that can not pause

A player that is stopped for a pause shows as paused until the pause timeout of 30 s, and as idle
from then on. In the examples the Kitchen speaker is a Sendspin speaker without a pause of its
own, so a pause stops it.

### PAUSE-1 · A pause on a player that can not pause is not the end of its queue, which shows as paused until the pause timeout

The Kitchen speaker is paused 5 s into a track of its queue, also into its last track. The speaker
is stopped once, and clients see the player and its queue go from playing to paused, never idle in
between. The queue is paused on that track at 5 s, and it still is 5 s later. A sleep timer to the
end of the track still waits for the queue to play on. After the pause timeout of 30 s the player
and its queue are idle there and the sleep timer is ended; the queue still is idle a minute later,
and play still plays the track on from 5 s. A second pause meanwhile sends the speaker nothing,
and the pause timeout still counts from the first.

- End-to-end: **yes** for the first seconds of a pause on the last track of its queue: the
  `elapsed_tracks_pause` check of the lab on its Sendspin player, which resumes 5 s after the
  pause; **possible with** a check of the lab that follows its Sendspin player and its queue
  through a pause that lasts longer than the pause timeout, for the rest.
- Proven by:
  - `test_paused_queue.py::test_a_pause_on_a_player_that_can_not_pause_is_not_the_end_of_its_queue`
  - `test_queue_paused_by_a_stop.py::test_a_queue_paused_with_a_stop_shows_as_paused_until_the_pause_timeout`
  - `test_queue_paused_by_a_stop.py::test_a_second_pause_does_not_lengthen_the_pause`

### PAUSE-2 · Play on a queue paused on a player that can not pause plays on from its pause

The Kitchen speaker is paused 5 s into a track of its queue and resumed: the user presses play.

| The play | Then |
|---|---|
| comes while the speaker shows as paused, or once it is idle after the pause timeout: 4.5 s, 5 s, 5.5 s or 40 s after the pause | The track plays on from 5 s. Within the pause timeout, clients see the player and its queue go from paused to playing, never idle in between, and the pause timeout no longer counts. In the last track of the queue, once the track has played to its end, the queue is taken for ended after 5 s as any other. |
| comes on a speaker that is slow to start, and the pause timeout falls meanwhile | Clients see the player go from paused to playing, never idle in between, and the pause timeout no longer counts. |
| is taken by the speaker, which never plays | The player is idle a pause timeout after the play. |
| is followed by a pause before the speaker plays | The pause stops the speaker again: the player stays paused, and a play after that plays the track on from 5 s. |
| comes while the speaker still fades the music out for the pause, as a Sendspin player does | The play waits until the fade has played out and the speaker stopped, then plays the track on from 5 s. |

- End-to-end: **yes** for a play 5 s after the pause: the `elapsed_tracks_pause` check of the lab
  on its Sendspin player, which resumes 5 s after the pause; **possible with** a check of the lab
  that presses play on its paused Sendspin player, for the rest a speaker that is slow to start.
- Proven by:
  - `test_paused_queue.py::test_a_queue_paused_on_a_player_that_can_not_pause_plays_on_from_there`
  - `test_queue_paused_by_a_stop.py::test_play_on_a_queue_paused_with_a_stop_plays_on_from_the_pause`
  - `test_queue_paused_by_a_stop.py::test_a_resume_shortly_before_the_pause_timeout_plays_on`
  - `test_queue_paused_by_a_stop.py::test_a_resume_that_never_plays_leaves_its_player_idle`
  - `test_queue_paused_by_a_stop.py::test_a_pause_during_a_resume_stops_the_start_and_stays_paused`
  - `test_queue_paused_by_a_stop.py::test_a_resume_during_the_fade_of_a_pause_waits_for_it_and_plays_on`

### PAUSE-18 · A queue paused on a player that can not pause keeps its position

The Kitchen speaker is paused 5 s into a track of its queue, which it plays as one flow stream or
track by track. Whether the stopped speaker reports no stream anymore, or still names the stream
it stopped and reports its start as its position, the queue stays on that track at 5 s, and play
plays it on from there. A Voice PE paused 5 s into the second track of its flow stream plays over
Sendspin and reports over its Home Assistant media player, which flickers to playing at 0 s after
the pause timeout: the queue stays on the second track at 5 s, and play plays it on from there.

- End-to-end: **possible with** a check of the lab that reads the queue of its paused Sendspin
  player, in flow mode and track by track; **not possible** for the Voice PE, as the lab has no
  Home Assistant media player.
- Proven by:
  - `test_queue_paused_by_a_stop.py::test_a_queue_paused_with_a_stop_keeps_its_position`
  - `test_queue_paused_by_a_stop.py::test_a_flow_queue_stopped_in_its_second_track_resumes_that_track`

### PAUSE-20 · Play next on a queue paused on a player that can not pause goes right after the paused track

The Kitchen speaker plays the first of three tracks of its queue track by track, has fetched the
second one, and is paused 5 s in. A track played next, or a track of the queue moved to play
next, goes right after the paused track: the speaker no longer has the second one. Play plays the
paused track on from 5 s first.

- End-to-end: **possible with** a player of the lab without a pause of its own that plays track by
  track.
- Proven by:
  `test_queue_paused_by_a_stop.py::test_play_next_on_a_paused_queue_plays_right_after_the_paused_track`

### PAUSE-19 · A stop, a clear, other music or an announcement ends the pause of a player that can not pause

The Kitchen speaker is paused 5 s into a track of its queue. When the user stops it or clears its
queue, the player is idle at once and nothing happens at the pause timeout; after the stop the
queue keeps its place at 5 s. Another track played on the queue plays at once, also past the
pause timeout. After an announcement the player is idle, and play plays the track on from 5 s.

- End-to-end: **possible with** a check of the lab that stops, clears, plays on or announces on
  its paused Sendspin player.
- Proven by:
  - `test_queue_paused_by_a_stop.py::test_a_stop_or_a_clear_ends_the_pause_at_once`
  - `test_queue_paused_by_a_stop.py::test_other_media_takes_the_place_of_the_pause`
  - `test_queue_paused_by_a_stop.py::test_an_announcement_ends_the_pause_and_the_queue_plays_on_from_it`

### PAUSE-22 · A speaker that would stop for a pause shows its queue as paused

A speaker has a pause of its own, but can not resume what it plays now, so its pause would stop
it: a Sonos speaker in a track it does not get as a file, or a renderer whose user replaced its
pause with a stop. It is paused 5 s into a track of its queue. It is stopped instead of paused,
and shows as paused as a speaker without a pause of its own does; play plays the track on from
5 s.

- End-to-end: **possible with** a Sonos speaker in the lab that plays a track it does not get as
  a file.
- Proven by:
  - `test_queue_paused_by_a_stop.py::test_a_speaker_that_would_stop_for_a_pause_shows_its_queue_as_paused`
  - `tests/providers/sonos/test_player.py::test_a_speaker_stops_on_a_pause_it_could_not_resume`
  - `tests/providers/dlna/test_lifecycle.py::test_a_renderer_set_to_stop_for_a_pause_stops_on_a_pause`
  - `tests/providers/musiccast/test_player.py::test_a_zone_that_plays_from_music_assistant_stops_on_a_pause`

### PAUSE-21 · A sync group paused on speakers that can not pause keeps its speakers

The sync group Downstairs of the Kitchen and Office speakers, neither of which can pause, plays
its queue and is paused. Its leader is stopped, and the group and both speakers show as paused,
never idle in between. The group keeps its speakers, also past the idle grace in which a group
that plays nothing lets them go, and play plays the queue on with the same speakers without
grouping them again. At the pause timeout or on a stop the group and its speakers are idle and
free again, and the queue keeps its place. The same holds for a group whose leader has a pause of
its own that would stop it (PAUSE-22).

- End-to-end: **possible with** a sync group in the lab of speakers without a pause of their own.
- Proven by:
  - `test_queue_paused_by_a_stop.py::test_a_paused_sync_group_keeps_its_speakers`
  - `test_queue_paused_by_a_stop.py::test_play_on_a_paused_sync_group_plays_on_with_the_same_speakers`
  - `test_queue_paused_by_a_stop.py::test_a_paused_sync_group_lets_its_speakers_go_when_the_pause_ends`

## A live source that pauses

A live source of a plugin, such as Spotify Connect, has no audio while it is paused, so its stream
ends and the speaker is stopped. The player stays paused for a client, as with a queue. In the
examples a Spotify Connect session plays on the Kitchen speaker, which has no pause of its own.

### SOURCE-1 · A live source that pauses leaves its player paused

Spotify is paused, in its app or on the Kitchen player. The speaker is silent at once, and clients
see the player go from playing to paused, never idle in between, with the song and the source it
had. A speaker that can stay connected while it waits is held instead of stopped. The Office speaker
that plays along with Kitchen over AirPlay shows as paused as well, for as long as Kitchen does.

- End-to-end: **possible with** a Spotify Connect session in the lab that can be paused.
- Proven by:
  - `test_paused_live_source.py::test_a_paused_live_source_leaves_its_player_paused`
  - `test_paused_live_source.py::test_a_speaker_that_can_be_held_keeps_its_connection`
  - `test_paused_live_source.py::test_a_player_synced_over_an_audio_protocol_pauses_with_its_leader`

### SOURCE-2 · Play on a player with a paused live source resumes the source

Spotify is paused on the Kitchen player and the user presses play there. The command goes to
Spotify, which plays on: clients see the player go from paused to playing, never idle in between.
Playback goes on past the pause timeout of that pause, also when the speaker is slow to start and
the pause timeout falls meanwhile. A speaker that never gets to play is idle a pause timeout after
the resume, and one whose stream ends after the resume is idle at once. When Spotify pauses again
before the speaker plays, the start is stopped and the player stays paused.

- End-to-end: **possible with** a Spotify Connect session in the lab that can be paused, for the rest
  a speaker that is slow to start.
- Proven by:
  - `test_paused_live_source.py::test_play_on_a_paused_live_source_goes_to_the_source`
  - `test_paused_live_source.py::test_a_resume_shortly_before_the_pause_timeout_plays_on`
  - `test_paused_live_source.py::test_a_resume_that_never_plays_leaves_its_player_idle`
  - `test_paused_live_source.py::test_a_resumed_live_source_that_ends_leaves_its_player_idle`
  - `test_paused_live_source.py::test_a_pause_during_a_resume_silences_the_speaker`

### SOURCE-3 · A paused live source goes idle at the pause timeout and can still be resumed

Spotify stays paused on the Kitchen player. After the pause timeout of 30 s the player is idle, as
it is after the pause of its queue. It keeps the source and the song, and play still resumes
Spotify.

- End-to-end: **possible with** a Spotify Connect session in the lab that can be paused.
- Proven by:
  `test_paused_live_source.py::test_a_paused_live_source_goes_idle_at_the_pause_timeout`

### SOURCE-4 · A paused live source that ends or is stopped leaves its player idle

Spotify is paused on the Kitchen player. The user stops the player, within the pause timeout or
after it, Spotify itself ends the session, or it plays on on the Office player: the Kitchen player
is idle and back on its own queue. A stop by the user also ends the session of Spotify.

- End-to-end: **possible with** a Spotify Connect session in the lab that can be paused.
- Proven by:
  - `test_paused_live_source.py::test_a_stop_of_a_paused_live_source_lets_it_go`
  - `test_paused_live_source.py::test_a_source_that_ends_while_paused_leaves_its_player_idle`
  - `test_paused_live_source.py::test_a_paused_live_source_that_moves_leaves_its_player_idle`

### SOURCE-5 · Other audio on a player with a paused live source plays at once

Spotify is paused on the Kitchen player. Music played on its queue starts at once and takes the
place of Spotify. An announcement plays without waiting for the player to go idle and leaves
Spotify on it: the player is idle after the clip, and play resumes Spotify. When the Kitchen player
joins the Office player and that plays, it plays along, also past the pause timeout. So does a
speaker that plays something of its own by then.

- End-to-end: **possible with** a Spotify Connect session in the lab that can be paused.
- Proven by:
  - `test_paused_live_source.py::test_other_media_takes_the_place_of_a_paused_live_source`
  - `test_paused_live_source.py::test_an_announcement_on_a_paused_live_source_leaves_the_source`
  - `test_paused_live_source.py::test_a_paused_player_that_joins_a_group_plays_along`
  - `test_paused_live_source.py::test_what_the_speaker_plays_itself_outlasts_the_pause_timeout`

### SOURCE-6 · A pause that did not reach the speaker is not shown

Spotify is paused and plays on before the Kitchen speaker has stopped, or the speaker refuses to
stop: the player shows as playing, and as idle once the speaker stops later. A Spotify that pauses
because the user stopped the player leaves it idle, also when the speaker reports the stop late. So
does one that pauses before the speaker got to play it. A pause of a source that does not play on the Kitchen player does nothing there.

- End-to-end: **no**: it needs a speaker that refuses a stop or reports it late.
- Proven by:
  - `test_paused_live_source.py::test_a_source_that_pauses_because_of_a_stop_leaves_its_player_idle`
  - `test_paused_live_source.py::test_a_source_that_pauses_while_its_player_still_stops_leaves_it_idle`
  - `test_paused_live_source.py::test_a_source_that_pauses_before_its_player_plays_leaves_it_idle`
  - `test_paused_live_source.py::test_a_source_that_plays_on_before_the_speaker_stopped_is_not_paused`
  - `test_paused_live_source.py::test_a_speaker_that_refuses_the_pause_is_not_paused`
  - `test_paused_live_source.py::test_a_pause_of_another_source_leaves_the_player_alone`

### SOURCE-7 · A sync group with a paused live source keeps its speakers

Spotify plays on the sync group Downstairs of the Kitchen and Office speakers and is paused. The
speakers are silent, and the group and both speakers show as paused, never idle in between. The
group keeps its speakers, also past the idle grace in which a group that plays nothing lets them
go, and play resumes Spotify on the same speakers without grouping them again. A speaker taken out
of the group meanwhile, the Kitchen speaker that leads it as well, is free at once. At the pause
timeout, on a stop of the group or of one of its speakers, or when Spotify ends the session, the
speakers are idle and free again; a stop also ends the session of Spotify.

- End-to-end: **possible with** a Spotify Connect session in the lab that can be paused, on a sync
  group.
- Proven by:
  - `test_paused_live_source.py::test_a_paused_sync_group_keeps_its_speakers`
  - `test_paused_live_source.py::test_play_on_a_paused_sync_group_plays_on_with_the_same_speakers`
  - `test_paused_live_source.py::test_a_speaker_taken_out_of_a_paused_sync_group_is_free_at_once`
  - `test_paused_live_source.py::test_a_paused_sync_group_lets_its_speakers_go_at_the_pause_timeout`
  - `test_paused_live_source.py::test_a_stop_of_a_paused_sync_group_lets_the_source_go`
  - `test_paused_live_source.py::test_a_sync_group_whose_source_ends_while_paused_goes_idle`

## A player's own queue as its source

Every player has a queue of its own, which is its source whenever nothing else is. Clients name
that queue by the id of its player, as the player's source list does, while the player holds it by
the id of the queue. A command that names the queue the way a client does reaches it. In the
examples the Den speaker plays its own queue.

### SOURCE-8 · A player that is handed the queue it plays keeps playing

A client selects the own queue of the Den speaker as its source while the speaker plays it, by the
id of the player or without naming a source. The speaker is not stopped and plays on from its
queue. Clients see that queue as Den's source by the id of Den, as Den's source list names it.

- End-to-end: **yes**.
- Proven by: `test_own_queue_source.py::test_a_player_that_is_handed_its_own_queue_again_plays_on`

### SOURCE-9 · The own queue selected again after an app took over is the one the player follows

An app on the Den speaker takes it over from its queue, and a client selects the own queue again,
by the id of the player or without naming a source. The player has its own queue as its source
again, and the queue follows the player.

- End-to-end: **possible with** a speaker in the lab with a streaming app of its own.
- Proven by:
  `test_own_queue_source.py::test_a_player_that_selects_its_queue_back_holds_it_by_the_queue_id`

### SOURCE-10 · A resume that names the own queue the way a client does plays the queue

The queue of the Den speaker is stopped and a client resumes it by the id of the player. Or an app
took the speaker over, and a client resumes it with the media it was shown for the player, which
names the queue by the id of the player and has no playback session of its own to stream from.
Either way the queue resumes on the speaker and is its source again.

- End-to-end: **possible with** a speaker in the lab with a streaming app of its own, for the
  resume with the media.
- Proven by:
  - `test_own_queue_source.py::test_a_resume_of_the_queue_by_the_player_id_plays_the_queue`
  - `test_own_queue_source.py::test_media_a_client_hands_back_plays_as_the_queue_it_came_from`

### SOURCE-11 · Shuffle and repeat for the own queue reach it while it is the source

A client turns shuffle or repeat on for the source of the Den speaker and names its own queue by
the id of the player: the queue shuffles or repeats. Once an app on the speaker has taken it over,
the command is refused because that source no longer plays there, and the queue is left as it was.

- End-to-end: **possible with** a speaker in the lab with a streaming app of its own, for the
  refusal.
- Proven by:
  - `test_own_queue_source.py::test_a_queue_command_aimed_at_the_queue_by_the_player_id_reaches_it`
  - `test_own_queue_source.py::test_a_queue_command_aimed_at_a_queue_that_lost_the_player_is_refused`

## Moving music to another player

A move of the music of one player to another swaps the queues of the two players: the player the
music moves to holds the queue that plays it, with its items, position and play settings, and the
player it came from holds the other player's queue, emptied. Each player keeps its name, its
queue settings and the repeat, shuffle, Autoplay and crossfade it showed. In the examples the
music of the Den speaker moves to Kitchen.

### MOVE-1 · A move swaps the queues of the two players

Den plays with repeat on and its own Autoplay setting; a browser player that has no stored
settings had shuffle on. The music of Den moves to the browser player, which plays it with
repeat on and shuffle off, while Den is stopped, with an empty queue, and still shows repeat on.
Den keeps its Autoplay setting and the browser player has none. After a restart and a new
connection of the browser, each player holds the queue it held before, with its content.

- End-to-end: **possible with** a browser player connected to the lab's server.
- Proven by: `test_queue_move.py::test_a_move_swaps_the_queues_of_the_two_players`

### MOVE-2 · A second move of the same music finds the queue the first one emptied

Den takes 40 s to stop for a move of its music to Kitchen. A second move of Den's music, to
Kitchen again or to Office, sent meanwhile, waits for the first one. It then finds Den's emptied
queue and fails as there is nothing to move. Kitchen plays the music, and Office plays nothing.

- End-to-end: **no**: it needs a device that takes that long over a stop.
- Proven by: `test_queue_move.py::test_a_second_move_of_the_same_music_finds_the_queue_the_first_one_emptied`

### MOVE-3 · A step on a stopped player plays nowhere once its music moved away

Den, with three tracks, went to the second one with a Next and is stopped. Another Next soon after
shows the third track and would play it after a second (BUSY-16), but within that second Den's
music moves to Kitchen. Kitchen holds the queue on the third track and stays stopped, and what the
Kitchen speaker reports afterwards reaches its queue.

- End-to-end: **yes**. Send the move right behind the second Next.
- Proven by: `test_queue_move.py::test_a_step_on_a_stopped_player_does_not_play_on_the_player_its_queue_moved_to`

### MOVE-4 · What Autoplay still looked for on the target does not land on the source

Kitchen plays a track of its own and Autoplay looks for what follows it, which takes a while.
Meanwhile Den's music moves to Kitchen. The tracks Autoplay finds afterwards are not added to the
queue Den holds now, which stays empty.

- End-to-end: **no**: it needs an Autoplay lookup that takes long.
- Proven by: `test_queue_move.py::test_a_refill_of_the_target_that_ends_after_the_move_adds_nothing_to_the_source`

### MOVE-5 · A move ends the playback of a source that stopped by itself

The Den speaker stops by itself, without a stop from the server, and its music moves to Kitchen.
The audio of that playback is released, and the queue arrives at Kitchen without it.

- End-to-end: **possible with** a speaker in the lab that can be stopped at the device.
- Proven by: `test_queue_move.py::test_a_move_ends_the_playback_of_a_source_that_went_idle_by_itself`

### MOVE-6 · The stop of the source shows on the source only

Den plays for 30 s and its music moves to Kitchen without playing there. The Den speaker reports
its stop at once, or only after the move. Either way Kitchen holds the moved queue, stopped at
30 s, and does not show Den's playback, also while Den still reports that it plays; Den holds an
empty queue.

- End-to-end: **possible with** a speaker that reports its stop only after it was told to stop,
  for the late report.
- Proven by: `test_queue_move.py::test_the_stop_of_the_source_shows_on_the_source_only`

### MOVE-7 · Music added to the emptied queue starts from its beginning

Kitchen played a track of its own for 30 s and was stopped. Den's music moves to Kitchen, so Den
holds Kitchen's queue, emptied. A track added to it and played starts at 0 s, and Autoplay has
nothing of Kitchen's track to follow up on.

- End-to-end: **yes**.
- Proven by: `test_queue_move.py::test_music_added_to_the_emptied_queue_starts_from_its_beginning`

### MOVE-8 · A listener sees both queues complete from the first event of a move

Den plays with repeat on, and Kitchen had shuffle on. A listener inside the server reads both
players' queues at every queue event. At the first event that shows the swap, both queues already
hold their final content, current track, repeat, shuffle and name, and the last item a client can
no longer move.

- End-to-end: **no**: it reads the server from the inside, at each event.
- Proven by: `test_queue_move.py::test_a_listener_sees_both_queues_complete_at_the_first_event_of_a_move`

### MOVE-9 · Each player names its own queue as its source after a move

Den played its queue, and its music moves to Kitchen. Right after the move, Den names the queue it
holds now as its source, not the queue that moved, and Kitchen names the moved queue. Clients see
each source by the id of its player.

- End-to-end: **yes**.
- Proven by: `test_queue_move.py::test_each_player_names_its_own_queue_as_its_source_after_a_move`

### MOVE-10 · A restart for the DSP of the source does not start the music on the target

Den leads Kitchen in a group and has DSP on, on speakers that can not apply DSP to a group. Den's
music moves to Kitchen, which leaves Den on its own, so Den applies its DSP anew and would restart
what it plays. That restart leaves the music that moved to Kitchen alone: Kitchen stays stopped
when the move asked for no start, and plays the music once when it did.

- End-to-end: **possible with** two speakers in the lab that group and can not apply DSP to a
  group.
- Proven by: `test_queue_move.py::test_a_restart_for_the_dsp_of_the_leader_does_not_start_the_music_moved_to_its_follower`

### MOVE-11 · A play on a former member of a moved group does not play on the target

Kitchen and Office play the music of a universal group, which moves to Den. Kitchen and Office
stop and are on their own. For a few seconds after a stop a player still names the queue it
played; a play on Kitchen within that time does not start Den again, but finds Kitchen's own queue
empty.

- End-to-end: **yes**. Send the play within five seconds of the move.
- Proven by: `test_queue_move.py::test_a_play_on_a_former_member_of_a_moved_group_does_not_play_on_the_target`

### MOVE-12 · A target that plays a live source during a move plays the moved music after it

Kitchen plays a live source of a plugin while Den's paused music moves to it. The move starts
nothing, so the live source plays on. Right after the live source ended, a play on Kitchen resumes
the moved music where Den paused it, not the queue Kitchen held before the move.

- End-to-end: **possible with** a plugin source (such as Spotify Connect) in the lab.
- Proven by: `test_queue_move.py::test_a_target_that_plays_a_live_source_during_a_move_plays_the_moved_music_after_it`

### MOVE-13 · Music found for a queue that played to its end does not start where it moved to

Den played its last track to its end with Autoplay on, and Autoplay still looks for what follows
it. Within the seconds the server waits before it takes the queue for ended, Den's music moves to
Kitchen without a start. What Autoplay finds lands on the queue Kitchen holds now, and Kitchen
stays stopped.

- End-to-end: **no**: it needs an Autoplay lookup that takes long.
- Proven by: `test_queue_move.py::test_music_found_for_a_queue_that_played_to_its_end_does_not_start_where_it_moved_to`

### MOVE-14 · A paused track that moves without a start is reported on its source only

Den paused its track at 15 s, and its music moves to Kitchen without a start. Den's play of the
track is reported as played and to the music provider that streamed it. Nothing reports a play of
it on Kitchen, for a track of 60 s and for one of 22 s, shorter than the interval of the reports.

- End-to-end: **possible with** a scrobbler or a music provider that shows what was reported.
- Proven by: `test_queue_move.py::test_a_paused_track_that_moves_without_a_start_is_reported_on_its_source_only`

### MOVE-15 · The queue of another player selected as a source moves to the player

Den plays its track for 20 s, and Kitchen selects Den's queue as its source, named by the id of
Den or by the queue's own id. Den's music moves to Kitchen as with a move: Kitchen plays the track
on from 20 s, Den is stopped with an empty queue, and each player names its own queue as its
source.

- End-to-end: **yes**, with the id of Den: a client does not know the queue's own id.
- Proven by: `test_queue_move.py::test_the_queue_of_another_player_selected_as_its_source_moves_to_the_player`

### MOVE-16 · An empty queue of another player selected as a source moves nothing

Kitchen plays and selects the queue of Den, which is empty, as its source. The selection fails as
there is nothing to move: each player keeps its queue, Kitchen plays on and names its own queue as
its source, and neither speaker gets a command.

- End-to-end: **yes**.
- Proven by: `test_queue_move.py::test_an_empty_queue_of_another_player_selected_as_its_source_moves_nothing`

### MOVE-17 · A user who may not use the other player can not take its queue as a source

Kitchen plays. A user who may only use Bedroom selects the queue of Kitchen as the source of
Bedroom, named by an id Kitchen had before. The selection is refused: Kitchen plays on with its
music, and Bedroom keeps its own empty queue as its source.

- End-to-end: **possible with** a user limited to one player of the lab.
- Proven by: `tests/controllers/webserver/test_legacy_player_ids.py::test_queue_selected_as_source_by_a_legacy_id_needs_access_to_its_player`

### MOVE-18 · A move between sync groups that share speakers plays on every speaker of the target

A sync group of Kitchen, Office and Den plays, and its music moves to another sync group that
shares speakers with it: one that Kitchen leads as well, or one that Living leads and that has all
three as members. The target plays on all of its speakers from the start, for a group with fixed
members and for a dynamic one, also when Kitchen reports only after the command, one by one, that
it let go of its members.

- End-to-end: **possible with** three AirPlay receivers: the source plays on two of them, and the
  third one leads the target.
- Proven by: `test_queue_move.py::test_a_move_between_sync_groups_that_share_speakers_plays_on_all_of_the_target`

## Songs of a Music Quiz

A Music Quiz plays its songs through the queue of the player it runs on. What a display shows must
not give a song away.

### QUIZ-1 · A song people have to guess is hidden on displays until its answer is shown

A quiz without a name plays a song on Kitchen. The speaker and the clients get "Music Quiz" with
the Music Assistant logo, without an artist or an album. The next song is queued behind it and goes
to the speaker the same way. When the answer is shown, the player shows the title, artist, album
and cover of the song, and the next one stays hidden.

- End-to-end: **possible with** a game that is played through the API of the Music Quiz.
- Proven by: `test_music_quiz_display.py::test_a_song_is_hidden_from_the_speaker_until_it_is_shown`

### QUIZ-2 · The song of a Trivia answer shows what it is

A Trivia question is answered and its song starts on Kitchen. It is part of the answer, so the
speaker gets its own title and artist.

- End-to-end: **possible with** a game that is played through the API of the Music Quiz and an AI
  engine for its questions.
- Proven by: `test_music_quiz_display.py::test_the_song_of_a_trivia_reveal_is_shown`

### QUIZ-3 · The music of a Trivia game plays on under the questions

Kitchen plays its own music when a Trivia game of two questions starts on it. A random song opens
the game, hidden, as a later question may be about it. The song of the first answer starts when the
answer is shown and plays on under the second question, until the second answer brings its own song.
After the last answer the music stops and Kitchen has the queue of before the game back.

- End-to-end: **possible with** a game that is played through the API of the Music Quiz and an AI
  engine for its questions.
- Proven by: `test_music_quiz_display.py::test_the_music_of_a_trivia_game_plays_on_under_the_questions`

### QUIZ-4 · A slow speaker holds up no Trivia question

Kitchen takes long to start a song. The questions of a Trivia game open without waiting for it. The
song of the first answer starts when the second question is open already, and plays under that one;
the song that opened the game never plays. A reset of the game stops the music.

- End-to-end: **no**: a run can not make a speaker start late at the right moment.
- Proven by: `test_music_quiz_display.py::test_a_trivia_song_that_starts_late_plays_under_the_next_question`
