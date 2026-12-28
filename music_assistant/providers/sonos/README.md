# Sonos Player Provider

The Sonos provider plays to speakers on the S2 firmware over their local API (`aiosonos`). A speaker plays a Music Assistant queue out of a cloud queue: it reads its upcoming items from endpoints on our server (`cloud_queue.py`) and fetches the audio of each item on its own schedule. Speakers on the S1 firmware have a provider of their own (`sonos_s1`).

## Routes

`SonosPlayer._route` picks how a speaker gets what it plays (`SonosRoute`):

| Route | Media | Cloud queue path |
|---|---|---|
| `CLOUD_QUEUE` | an item of a queue; a radio station or live source queued as an item, when lossless | `/sonos_queue/<queue id>/<tag>/v2.3/` |
| `FLOW_ITEM` | a queue in flow mode, when lossless: one stream as the only item | `/sonos_queue/<queue id>/<tag>/v2.3/` |
| `STREAM_ITEM` | a lossless stream that is no queue item: a selected live source, or the stream of a universal group the speaker is a member of | `/sonos_queue/<speaker id>/v2.3/` |
| `STREAM_URL` | a compressed stream without an end, over the speaker's stream URL | none |

An announcement plays as an audio clip (`play_announcement`). One that comes in through `play_media` instead is a cloud queue of one item under `/sonos_queue/<speaker id>/v2.3/`.

## 5.1 on a soundbar

A soundbar plays 5.1 only in Dolby Digital Plus (E-AC-3) over HLS: every channel comes from its own speaker, and a soundbar without surround speakers renders them with its own drivers. In the other codecs it takes, more than two channels go wrong without an error:

* Of six-channel FLAC over HLS it plays front left and front right, and drops the rest. As a file, 5.1 FLAC and WAV are refused.
* Six-channel ALAC over HLS plays silent.
* Multi-channel AAC can leave a soundbar silent until its power is cut.

The soundbar changes the volume of a Dolby Digital Plus stream to bring its dialogue level to -20 dB. Core marks the stream with that level, so 5.1 music plays about as loud as stereo music in FLAC.

So `SonosPlayer.playable_formats` lists six channels for that codec and for nothing else, and only for the soundbars Sonos names Dolby Digital Plus for. The Arc, Arc SL, Arc Ultra and Beam Ultra go by their model name (`SURROUND_SOUNDBAR_MODELS`). The Beam (Gen 2) goes by its model number (`SURROUND_SOUNDBAR_MODEL_IDS`, `model` in the info of the local API), because both generations of the Beam are named "Beam". What is described here was measured on a Beam (Gen 2).

The user turns it on with the output channels setting of the soundbar. Core then sends an item with more than two channels in Dolby Digital Plus, while the soundbar plays alone, and everything else as before: stereo music goes out in FLAC, which the soundbar spreads over its surround speakers itself, and a group stays stereo (see "A layout in another codec" in the README of the streams controller). The format is listed behind MP3, so it is not the codec of a playback quality level. Its cloud queue item is that of a track in FLAC over HLS, apart from the codec in the URL. The URL of an item further ahead in the window can still name FLAC, as its channel count is not known yet: the stream server goes by the item once the soundbar fetches it, so the window the soundbar holds plays right.

All of these soundbars decode Dolby Atmos, which Dolby Digital Plus carries as an extra layer, so the codec is declared for audio passthrough (`PlayableFormat.passthrough`). With Dolby Atmos picked in the Audio passthrough setting of the soundbar, a local Atmos file goes out as copied frames instead of a new encode, over the same HLS stream (see "Audio Passthrough" in the README of the streams controller).

## Addressing

### The cloud queue path

A queue is read under `/sonos_queue/<queue id>/<tag>/v2.3/<endpoint>`. The tag (`cloud_queue_path_tag`) is the address of the cloud queue state a speaker keeps:

* It does not name a speaker: a hand-over moves that state to another speaker, while the speakers of the group keep reading the path their leader was loaded with.
* It is not the queue alone: two speakers must never read one state. A speaker that dropped off the network keeps what it loaded, because its stop never reached it. On a path that named only the queue, its reads would reach the speaker that plays the queue now, and it would play that session too.

A speaker mints its tag at its first `CLOUD_QUEUE` or `FLOW_ITEM` load and keeps it through whatever it plays or stops next: a reload, another queue, a stream, a stop, an announcement. A speaker reads the window of what it plays until it accepts its next load, and an empty window served in that gap stops what it plays, so the path it reads keeps answering across a load. The tag goes with the cloud queue state to the speaker a hand-over moves it to. It is retired when another speaker loads a queue this speaker still holds (`_retire_other_holders`): the path of the speaker that missed its stop gets 501 from then on, and that speaker no longer counts as rendering a group's queue, which `can_hand_over_session` and `_sync_group_plays_on` ask before a hand-over. The rest of what it loaded stays as it was.

The queue in the path is the one the speaker was loaded with. Only the tag decides which speaker answers.

A path without a tag, `/sonos_queue/<speaker id>/v2.3/<endpoint>`, names the speaker itself. Announcements and stream items use it: they belong to the speaker and are never handed over.

### Stream URLs

The renderer slot of a stream URL (`/single/<session>/<queue>/…/<renderer>.<fmt>`, `/flow/…`) names the queue in what a cloud load of the speaker's own queue or of a group player's queue serves: the window items and the flow item (`_renderer_id_for`). The queue id stands for the own protocol of the queue's player, whichever output that player has selected, and the stream server resolves it at every request (`PlayerController.get_output_protocol`): for the speaker's own queue the speaker, for a sync group its leader at that moment, also after a change of leader. Everything else names the speaker: a stream over the speaker's stream URL (`STREAM_URL`), which is never handed over; an item of a member's queue that the speaker plays for its group, so it stays with the speaker also once that member left the group; and a selected live source (`/source/…`). The stream of a universal group and an announcement have URLs of their own, without a renderer slot.

## The state of a cloud queue

| Attribute | Holds | At a hand-over |
|---|---|---|
| `cloud_queue_id` | the queue the speaker loaded | moves |
| `cloud_queue_path_tag` | the tag of its path | moves |
| `_loaded_session_id` | the playback session of the load | moves |
| `cloud_queue_version` | the version the speaker caches the window by | moves |
| `cloud_queue_item_generation` | the load generation in the item ids | moves; the sender's goes up |
| `_window_item_ids`, `_window_open_end` | the window served last | move |
| `_served_bindings` | what was served for each item id the speaker fetched | move |
| `_renders_group_queue` | whether, at its load, the queue was a sync group's whose stream the speaker renders as its leader | moves |

`_forget_queue` lets go of the queue (a stop, an eviction, a source of the speaker itself such as TV or line-in, a stream URL, a stream item) and keeps the tag.

## Replies

* A path with a tag is answered by the speaker that holds the tag, from what it holds now. A stream item or an announcement it plays is a window of that one item. One that holds nothing (after a stop, an eviction, a source of the speaker itself such as TV or line-in, or a stream URL) answers with an empty window with both ends flagged, its version, the context `mass:unknown`, and 204 for a report.
* A path without a tag is answered by the speaker with that id.
* A path that no speaker answers gets 501: a tag from before a server restart, a retired tag, an id that is no speaker's.

## Playback another controller loaded

A controller that uses UPnP, such as the Sonos integration of Home Assistant, can load a URL or play the speaker's own queue. The local API then reports a group that plays an item in a container without a type, name, id or service, unless the controller sent a title along. `update_attributes` reports that as the source `external`, with the controls the speaker says it accepts. It has no media: the local API does not tell what plays.

The container is nameless for a moment in our own playback too. At a stop the speaker drops the name a few milliseconds before it reports idle, while it still reports our item. An AirPlay session plays up to a few hundred milliseconds before it is named, and reports no item. `_plays_nameless_load` leaves both out.

## Load generation

Every load raises `cloud_queue_item_generation`, and the ids of its items go out as `<item id>@<generation>`. A report or read that names an item of an earlier load is told apart from one of the current load, also when the same track is loaded again. The generation is not part of the path, so the path a speaker reads answers until the speaker accepts the next load.

## A hand-over when the leader leaves

When the Sonos speaker that leads a native group leaves it, Sonos picks a member that goes on with a copy of what played. While music plays, that member asks for the rest of its track at once. A leader that hands over passes its cloud queue state on without an await, so that first request is answered.

* **A leader removed from its group in Music Assistant:** for a sync group, the sync group names the new leader (`can_hand_over_session`); for the own queue of the leader's player, core leaves the pick to Sonos (`hands_over_own_queue`). The old leader steps out of the native group (`_step_out_of_group`) and hands its state to the member Sonos picked. An own queue moves to the player of that member on the conditions of a move in the Sonos app (below), and before `set_members` returns: core goes on with the old leader's player right after (a power off stops it when it still shows as playing), which then holds the other queue, emptied. A queue that did not move is transferred by core to a member of its own choice if it still has items.
* **A sync group's leader taken out in the Sonos app:** the speaker reports the move (`GroupCoordinatorChanged`), hands its state over, reads the new leader back and tells the sync group, which follows it (`on_session_moved`).
* **A leader that plays its player's own queue, taken out in the Sonos app:** the speaker reports the move and hands its state over. If the new leader confirms its role in time, the queue moves to the player of that speaker (`move_playing_queue`) and plays on there without a reload, with the speaker itself as that player's active output; the player of the old leader gets the other queue, emptied, and has no active output once it is idle. The move holds the playback locks of both players from the moment the speakers moved: a play action on either (such as play, stop, next or seek) waits for it and then runs on the queue its player holds, as one asked for right after the move does. So a stop or a new play asked of the speaker that left acts on that speaker alone, and the group it left plays on. The queues stay where they are without that confirmation, when a command on either player still runs once the time for it is up, when one of the two speakers is given something else to play first, or while a step (next or previous) on the queue has yet to start. A queue that was stopped, paused, cleared or started anew in the meantime stays too, and the new leader stops the copy it still plays. Until the hand-over is done, neither queue follows a player report (`changing_hands`) and the old leader passes on nothing its speaker reports.

A speaker hands over only the queue of a sync group it renders (`_renders_group_queue`) or the own queue of its player, and only while the item it holds is served in parts. A move in the Sonos app also needs the group to be playing, and for an own queue a new leader that does not play in flow mode: that speaker would end the window it builds next at that track, and the music with it. A removal of an own queue's leader in Music Assistant needs the same of every member, as Sonos picks the new leader only after the old one left; otherwise core transfers the queue to a member of its own choice, and starts it there again when it played. On any other move to a speaker Music Assistant controls, once that speaker leads the group: a speaker's own queue is transferred to the player of the new leader, which starts it again when its speaker still plays the moved copy (a paused queue transfers without starting), and any other queue is stopped.
