# Player Queues Controller Architecture

This document describes the architecture of the Music Assistant Player Queues Controller: how it
turns "play this" requests into actual playback, how the `PlayerQueue`/`QueueItem` model and the
controller's in-memory state relate, and how queue state is reconciled with what each player
actually reports. It is intentionally architecture-only — per-method behaviour lives in the code's
docstrings.

## Table of Contents

- [Overview](#overview)
- [Position in the System](#position-in-the-system)
- [Data Model](#data-model)
- [Invariants](#invariants)
- [State and Persistence](#state-and-persistence)
- [Concurrency Model](#concurrency-model)
- [Player-to-Queue State Reconciliation](#player-to-queue-state-reconciliation)
- [Look-Ahead and Buffering](#look-ahead-and-buffering)
- [Endless Mix, Dynamic Sources and Autoplay](#endless-mix-dynamic-sources-and-autoplay)
- [Smart Shuffle and Smart Fades Ordering](#smart-shuffle-and-smart-fades-ordering)
- [Track Resolution](#track-resolution)
- [Queue Item Origin](#queue-item-origin)
- [Play Counting and Resume](#play-counting-and-resume)
- [Module Layout](#module-layout)
- [Configuration](#configuration)

## Overview

The `PlayerQueuesController` is a core controller that turns requests to play media items into
actual playback on players. Each Music Assistant player owns one `PlayerQueue`, which holds that
player's queue items and playback state. The controller is responsible for three things: accepting
and applying enqueue requests, driving transport, and keeping the in-memory queue state reconciled
with what the player actually reports.

It is reached through a set of `player_queues/*` websocket API commands — grouped into queue
queries, transport, enqueueing, and queue mutation — and, in the other direction, broadcasts queue
lifecycle events (queue added/updated, items changed, elapsed-time progress, item played) that
clients and the rest of the system observe.

A player's `PlayerQueue` is normally its active source, but a player can also play something else
(an external or native source). The relationship is therefore deliberately a **loose coupling**:
the queue is the usual active source, not the only possible one.

## Position in the System

The controller subclasses `CoreController`, so it is a configurable core module with a manifest,
the domain `player_queues`, config entries, and a lifecycle. It sits between the sources of media
and the targets for playback, and coordinates with several sibling controllers:

- **Music Controller (`mass.music`)** — the heavy dependency for resolving *what* to play. It
  looks up media items by URI, expands artists/albums/genres/playlists/podcasts/folders into
  tracks, fetches dynamic radio and recently-played tracks, supplies resume positions, and records
  play counts. The queue controller resolves abstract media references into concrete
  `QueueItem`/`Track` lists through it.
- **Player Controller (`mass.players`)** — a bidirectional coupling. Outbound, the queue
  controller drives the player (stop/pause/play/enqueue-next, grouping/ungrouping, active-queue
  lookup) and serializes transport via the player's playback lock. Inbound, the player controller
  calls the queue controller's register/update/elapsed-time/detach/remove hooks, which is how the
  queue reconciles itself against real player state. Between the two, ids go through the
  binding (see Invariants).
- **Streams Controller (`mass.streams`)** — resolves a `QueueItem`'s stream details when loading
  and pre-loading items, and provides the audio-buffer primitive. It also drives next-track buffer
  warming: near the end of the item being streamed, or once a realtime source has delivered all
  of its audio, it calls back into the queue controller to prepare the audio buffer of the item
  that follows the streamed one.
- **Config Controller (`mass.config`)** — supplies this controller's own core config values
  (default enqueue options and selection modes), read back at enqueue time.
- **Cache Controller (`mass.cache`)** — persists and restores each queue's `PlayerQueueData` (its
  wire `PlayerQueue` snapshot plus the server-only state) and queue items per player across restarts.
- **Webserver / Auth (`mass.webserver.auth`)** — resolves the current/queue user for permission
  checks and for user-scoped operations (resume positions, recently-played), and carries the
  current user into background work.
- **Metadata Controller (`mass.metadata`)** — builds image URLs when constructing the playback
  payload for a queue item.
- **Plugin providers** — each one's `on_queue_start` is awaited right before newly enqueued media
  starts playing (a play, a replace, or a dynamic rebuild that starts playback), while the items
  from the start index on can still be changed. A plugin that fails is logged and playback starts
  anyway.

## Data Model

| Type | Role |
| --- | --- |
| `PlayerQueuesController` | The controller: owns all live `PlayerQueueData` records, exposes the API commands, and bridges player events to queue state. Subclass of `CoreController`. |
| `PlayerQueue` (models) | The **wire snapshot** of a queue — a simplified, client-facing view that is shared with API clients over the websocket. Carries the client-relevant playback state and behaviour flags: playback state, shuffle/repeat/crossfade/autoplay, flow mode, the `sources` (as `ItemMapping`s), the current item and index, and elapsed time. Everything on it goes to clients, and it has no cache logic of its own: `PlayerQueueData` stores it, without its derived fields. |
| `PlayerQueueData` (server) | The **complete, server-held state** of a queue (`state.py`). Wraps the wire `PlayerQueue` and adds the state that never leaves the server: the ordered `QueueItem` list, the full media items behind the dynamic `sources`, the enqueued parent items, the owning user, the transient stream-session fields, and runtime-only bookkeeping. Owns the cache (de)serialization for the pair. One per `queue_id`. |
| `QueueItem` | A single playable entry: the media-item reference, where it was played from (`origin`), the user whose play and progress it counts for (`userid`), whether Autoplay added it (`added_by_autoplay`), its resolved stream details, an ordering index, and per-item `extra_attributes` (e.g. playback speed, or the title to show instead of what the item is). Serializable to and from the cache. |
| `Player` / `PlayerMedia` | `Player` is the device whose real-time state the queue is reconciled against (state, active source, corrected elapsed time, type). `PlayerMedia` is the resolved playback payload (uri, images, ...) handed to the player for a queue item. |
| `MediaItemType` family | The source media abstractions (track, album, artist, playlist, podcast, podcast episode, audiobook, genre, browse folder, item mapping) that the controller expands/resolves into concrete tracks and `QueueItem`s before enqueueing. |

The distinction between the two queue types is central: `PlayerQueue` is the lightweight snapshot on
the wire, while `PlayerQueueData` is the full server-side record (one per `queue_id`) that owns it —
analogous to how the Player Controller pairs runtime state with the wire `Player` model.

## Invariants

- **Ids cross through the binding.** A `PlayerQueue` belongs to one player (a leaf player, a
  group player, or a sync leader). Wherever code goes from a queue to its player or back, it maps
  the id with `queue_id_for(player_id)` or `player_id_for(queue_id)`, so provider and transport
  commands for a queue target the correct player. Both take an exact id and return an id they do
  not know as it is; a legacy id of a player is not resolved. Every per-queue record on the
  controller, the saved queue in the cache and the queue settings are keyed by the queue id.

  A queue has an id of its own (`mq_` and 16 hex characters), which it gets when its player
  registers, linked to its player as described under
  [State and Persistence](#state-and-persistence). Code that skips the binding passes a queue id
  where a player id belongs, or the other way round.

  Two detectors in the test suite (`tests/distinct_queue_ids.py`) catch that in every test. A test
  fails when a key shaped like a queue id reaches the player registry or a player lock of the
  players controller, or when server code asks the queue controller for a queue by a player id.
  The summary at the end of the run lists the places of both. A few places take a player id on
  purpose (`queue_data_or_none`, `_resolve_queue_id` and the play action), so such a lookup for a
  call traced to a test is only counted. A test that builds a queue by hand, without a player that
  registers, gives it an id of its own with `bind_queue_id` (`tests/common.py`), on the controller
  or on a stand-in that has the binding (`use_queue_id_binding`, as `bare_queue_controller` and
  `mock_player_mass` give it). A stand-in that only copies the lookups (`UnlinkedQueueIds`) keeps
  the ids equal, and a stub that answers them itself gives what its test chose, so the detectors
  check a crossing only when a test reaches it with an id that came from the binding.

  An API client knows a queue only by the id of its player: the webserver names each queue that
  way when it serializes a result or an event for a client (see "What a Client Receives" in the
  webserver README), and `config/player_queues` lists only the settings of a queue that is the
  queue of its player. Settings under a queue id whose player is not known, such as those of a
  browser player that has not connected since the server started, are left out until the player
  is back.
- **One queue per player.** A `PlayerQueue` object is created when the players controller
  publishes a player and goes when the player is dropped (disabled or removed; only a removal
  deletes its saved state). A protocol has no queue: the queue of a player plays through whichever
  of its protocols renders the audio, and a player whose protocols are all detached keeps its queue.
  A move of the music to another player (`transfer_queue`) swaps the queues of the two players: the
  target gets the queue that holds the music, with its items, position and play settings, and the
  source gets the target's queue, emptied. A queue keeps its id; only the links change. A player
  that took the source's playback session over gets the queue the same way while it plays
  (`move_playing_queue`): the queue keeps its session, play state and position, and the source's
  new queue is idle. Within `changing_hands` neither queue follows a report of any player, so the
  stop of the player that steps out never reaches the moved queue; at the end each follows its
  player again. A room correction session holds the queue of its player the same way while a test
  signal plays, which the queue would take for its own item.
- **Active means active-source.** A queue is considered active only when the player's active source
  is this queue's id (or none); when inactive with no prior state it is forced idle.
- **Transitioning queues are skipped.** While a `queue_id` is marked as transitioning, incoming
  player updates for it are ignored, to avoid mid-track-change reconciliation glitches.
- **Media-time vs stream-time.** The queue's elapsed time is stored in media-time (usable directly
  as a resume position), whereas the player reports stream-time (post-atempo). The two are bridged
  by scaling with the current item's playback speed.
- **A replace swaps the queue's contents; it never empties it first.** The queue keeps playing what
  it has while the new media is resolved (one or more provider round-trips), and the items are
  exchanged in a single `update_items`, so clients never observe an empty queue with nothing
  playing in between. `load(keep_remaining=False, keep_played=False)` is that atomic swap; the
  dynamic path rebuilds its pool from index 0 for a replace rather than behind the playing track
  (which is what *play* wants). The queue keeps its old items while the pool is fetched, and player
  reconciliation is held off meanwhile, so a track change does not start a refill of the tail
  being replaced. The outgoing audio is released by `_cleanup_queue_audio_data` *before* the
  swap, while those items are still on the queue — afterwards nothing reaches them, and the track
  being started needs the source slot they hold.
- **Shuffle is a queue setting; only the media's own order overrides it.** Shuffle stays as the
  user left it across everything they play, except when the media carries an order of its own:
  starting an album, podcast, podcast episode, audiobook or radio station
  (`ORDERED_MEDIA_TYPES`) with *play* or *replace* switches shuffle off, because those are
  sequenced content, or a single endless stream for a radio station, rather than a pool of tracks.
  An artist counts as sequenced too when it plays its albums under an album order. Top tracks, an
  artist without library albums, and authors or narrators keep the queue's shuffle. An explicit
  `shuffle` argument on `play_media` sets the queue's shuffle for every
  enqueue option and always wins, and the first item of a batch decides for the whole batch — it
  is the only media type known before the items are resolved. Switching shuffle on or off goes
  through `set_shuffle`, so the items that stay in the queue are reshuffled or restored to their
  original order rather than left contradicting the queue's flag. Clearing the queue switches
  shuffle off with it. A dynamic queue is an always-on smart mix and forces shuffle on: *add* and
  *next* keep it on, and the options that can take the dynamic source away (*play*, *replace*,
  *replace next*) switch it off unless the command asks for shuffle, which `_enter_dynamic_mode`
  turns back on if the new media leaves the queue dynamic. The exception is a queue whose only
  source is a dynamic playlist that keeps its own order (`dynamic_playlist_keeps_order`, such as a
  smart playlist that hands out complete albums): shuffle stays off, and each batch is appended as
  the playlist gives it, without the recency gate, the mixing or the slot cap. Adding another
  source ends that and turns shuffle back on.
- **Shuffle only reorders the items it is meant to.** With the queue's shuffle on, *replace* and
  *replace next* shuffle their items, *play* shuffles only its own items (the upcoming items stay
  behind them in their order) and *add* mixes its items into the upcoming ones behind the
  play-next picks and in front of the Autoplay items. *Next* puts its items right behind what the
  player holds, as a block in their own order, on every queue and whatever the queue's shuffle;
  only `shuffle=True` on the command shuffles that block. A chosen start item stays first when
  any option but *add* shuffles its batch. Switching shuffle on reshuffles the play-next picks
  with the rest of the user's upcoming items, so the queue stops keeping them in front. The
  Autoplay items stay behind them, in the order Autoplay picked them: that batch is a mix of its
  own already.
- **Shuffle off restores the order the queue would have without shuffle.** Switching shuffle on
  records the order the queue is in, as each item's `sort_index`, and switching it off sorts the
  upcoming items on it; what played stays where it is. A move made while shuffle is on is undone
  with it. Items that enter a shuffled queue get the place `load` would give them without
  shuffle: the items of a *next* or a *play* stay in front of what was still to play, those of an
  *add* in front of the Autoplay items still to play, and those of a refill or Autoplay behind
  everything, in the order they were handed in. A move to another player and a snapshot keep the
  numbers with the items.

## State and Persistence

All live state lives in memory on the controller instance in one `PlayerQueueData` record per queue,
keyed by `queue_id` (`state.py`). Each record wraps the wire `PlayerQueue` and holds the rest of the
server-side state around it: the ordered `QueueItem` list, the full media items behind the dynamic
`sources`, the enqueued parent items, the albums already credited as played, the owning user,
the pinned Autoplay and crossfade overrides, the play-next picks and the Smart Fades batch end,
plus the runtime-only fields: the stream session and what it served or handed to the player, the
audio buffers made for the queue's items, the sleep timer and announcement holds, the
transitioning, halted and play-action flags, and the cache bookkeeping. `state.py` holds the full
list.

`PlayerQueueData` owns the pair's (de)serialization; the wire `PlayerQueue` carries no cache logic of
its own. Durable state is persisted to the cache controller under two categories — queue state (a
versioned envelope: the `PlayerQueue` snapshot without its derived fields, plus the enqueued and
source media, the credited albums, the owning user, the two toggle overrides, the play-next picks
and the Smart Fades batch end) and queue items — keyed by `queue_id`, with this controller's domain
as the provider. Writes are debounced, marked persistent and kept for years; both rows are written
once after a restore, and after that each category only when its content actually changed: the
items list only when the items change, and the state only when its persist-worthy content changes
(volatile playback-progress fields such as elapsed time are ignored), so neither is re-serialized on
every state tick. Restore is resilient — the queue's settings survive even if some media items no
longer deserialize, and an incompatible cache-format version is discarded rather than misread. A
live source plays when it is selected on a player, never from a queue, so one that a stored queue
still holds is restored in its place as an unavailable item, which playback skips. On
player registration `PlayerQueueData.from_cache` restores both, recomputes the dynamic-source flag,
resets the play-action-in-progress flag in case the server was killed mid-action and drops the
hold of an announcement (the runtime-only fields reset to their defaults); a queue without a
pinned override then follows the global Autoplay and crossfade defaults.

**The link between a player and the id of its queue.** The config tree `player_queue_ids`
stores `{player_id: queue_id}`, except for a player without a stored config, whose queue id
follows from its player id (see below); the controller loads it at setup into two maps, one per
direction. An entry is a link when its player id is a plain id (no `/`) and its queue id is a
string of the right shape. A link is kept only when no other link has its queue id and neither of
its ids is the other id of a link, nor its queue id a stored player id. Any other entry is dropped
with a warning, a tree that is no mapping is replaced, and the player gets an id again at its next
registration.

The players controller calls `ensure_queue_id` before the first state of a player is calculated,
so the player has its queue id from its first update on:

- a player without a stored config (a browser or app player that only exists while it is
  connected) gets the id derived from its player id: `mq_` and the first 16 hex characters of the
  SHA-256 of the player id. It is bound in memory and nothing is stored for it, and the same player
  gets the same id when it comes back. When that id is taken (by a live or dropped link, a stored
  link or a stored player id), the player gets a new id, and that link is stored. When the player
  gets a stored config (its first accepted save, or the players controller keeps it), its link is
  stored with it, and a rejected first save takes it out again;
- any other player without a link gets a new id, which is no stored player id and no id in the
  live or dropped links. The link is set in memory at once and goes to disk with the awaited config
  save of the registration (below).

Nothing is saved in the cache under a new queue id before its link is on disk, so a crash never
leaves rows that no stored link points at; a derived id needs no link. While the link is not on
disk, the queue keeps working in memory, the registration restores it from under the player id, and
each save of the queue first tries to save the config again. A failed config save logs a warning
and changes nothing on disk.

An older version keeps a queue under its player's id. `on_player_register` moves that to the
queue id before it restores the queue, and setup does the same for the settings of each player
that already has a link. A registration holds a lock per player while it moves, so two
registrations of one player (a disable and enable, a reconnect) do not move the same rows twice:

- the queue settings `player_queues/<player id>` replace those under the queue id, with
  `queue_id` set to it. Settings under either id that are no mapping, or whose `values` are no
  mapping, are dropped with a warning, so the queue gets the default settings;
- for a new link, one awaited save of `settings.json` stores the link and the moved settings
  together, also when there is nothing to move. When it fails, the saved queue stays under the
  player id and the queue is restored from there; the move happens at the first save of the queue
  that gets the config on disk;
- the saved queue moves only when there is a state row under the player id. When the player id
  has no items (no items row, or an empty list) and the queue id has items, the rows under the
  player id are deleted and the queue keeps the snapshot under its queue id: an older server that
  started after a downgrade saves the queue it found empty under the player id. The price is that
  a queue cleared on that older server comes back after the upgrade. Otherwise the cache
  controller's `move_entries` replaces the rows under the queue id by those under the player id in
  two committed statements, a `DELETE` and an `UPDATE` of the key, without decoding the rows; their
  expiry and persistent flag stay. A snapshot under the player id with items wins as a whole. An
  items row without a state row stays under the player id until the player goes. A player that was
  removed, or whose link changed, while the config was saved, has nothing moved;
- `PlayerQueueData.from_cache` then writes the queue id into the queue and each of its items as it
  builds them.

Each step is idempotent and a crash at any point converges at the next start: the link is on disk
before a row moves, settings that did not reach the disk are moved again at the next setup, and a
move cut off after its `DELETE` finds the rows still under the player id. A move that fails (the
cache can not be written) logs a warning and leaves the rows under the player id: the queue starts
this run with what its queue id holds, which is nothing at a first move, and the next registration
moves them by the same rules, so rows with items replace what the queue saved since. A broken saved
queue gives an empty queue, a broken settings node the default settings, one without the other, and
neither keeps the player from registering, nor does a broken link cost another player its link. The
cost is one `get_expiration` per registering player with nothing under its player id (two more
lookups of the items rows when there is a state row), and one awaited save of `settings.json` per
player that gets a stored link, once.

**A move.** `transfer_queue` and `move_playing_queue` store the link of both players, also for a
player without a stored config, whose queue is no longer the one its id derives from. They exchange
their settings nodes `player_queues/<queue id>`, each written with its `queue_id` rewritten, so
every player keeps its own queue settings; when only one of the two has a node, it moves to the
other key. The saved rows stay under their queue id, so they go with the queue.

**Removal.** A player removed for good loses its saved queue under its queue id and its player id
(`purge_saved_queue_of_player`), and its queue settings under both ids and its link
(`forget_queue_config`). A merge saves the config change before it deletes the absorbed queue's
rows; a removal by the user drops the live queue and its rows before the config. Both take the
exact player id, never a legacy id, so a removal that runs after the legacy id index was rebuilt
never touches the queue of the player that now answers to the removed id. A dropped link stays
known in memory until the server stops (a retired map per direction), so late events and the
removal steps that run after the config change still find the other id. A browser or app player
that is dropped when it disconnects loses its saved queue, and also a stored link when its queue
has no stored settings; with settings, the link stays and the player gets them back when it
returns. A derived queue id has no link to lose: the player gets it back when it returns. A
disabled player keeps its link, its settings and its saved queue.

`snapshot` returns a copy of a queue's content (its items and position, shuffle, sources,
Autoplay seeds, credited albums, play-next picks and user; not its settings), detached from the
live queue.
`restore` stops the queue and puts that content back without starting playback, so a provider
that borrows a queue, such as the music quiz, can give it back as it was. At shutdown the
controller stops every queue that plays or is paused in a stream session of its own, each within
`QUEUE_SHUTDOWN_STOP_TIMEOUT` seconds, and then writes the pending state of every queue.

## Concurrency Model

Transport and playback actions on a given queue are serialized through the player's shared playback
lock, obtained from the Player Controller. That lock is re-entrant, so nested actions on the same
queue do not deadlock. A request waits for the running one to finish, up to 120 seconds per lock,
and then fails with a busy error rather than run alongside it; the player controller's own commands
wait for it the same way. The queue's own pause and clear take no lock: they act at once, also while
a play action holds it. A stop takes the lock like a play action, and so does the stop that stands
in for a pause on a player without one and the stop a clear starts for a queue that plays. A next or
previous that still starts its item, and any start that still loads what it plays, gives the lock up
for a command that takes its place (see below). The lookup of what a play request plays (a big
artist, playlist or folder fetched through a throttled provider can take minutes) runs under that
lock, so it has a deadline of its own (`PLAY_REQUEST_RESOLVE_TIMEOUT`), which starts once the
request holds the lock: the wait for a running command does not count. When it runs out the request
fails and releases the lock, and that of the group holding the player, before it has changed the
queue, so the queue keeps its items, enqueued items, shuffle state and playback. The deadline does
not cover filling the managed pool of a queue that stays dynamic, which fetches the tracks of each
new source once the queue's sources are stored. The next-track handover takes the same lock and only
checks the queue once it holds it, so a track handed to the player after a wait is still the one
that follows the playing one. Queue edits (moves, deletes, refills) do not take the lock, so the
handover checks the queue again once the player has the track, and hands over the real next track
when an edit changed it meanwhile. While an action is in progress an "action in progress" flag is
surfaced on the queue and reported to subscribers. A command that starts a queue that does not play
raises it already while it waits for the queue's player, or the members of its group, to start up at
their power control.

A per-queue transitioning flag guards the window during track changes, so concurrent
player-update callbacks are skipped while a queue is mid-transition. A load that shuffles prepares
its new items from the list it started with, so `update_items` keeps the queue on its current item:
when the player moved on in the meantime, the index follows that item to where it now sits.

A next or previous (a step) moves the queue's current item at once, so clients show the new item.
A step on its own also plays that item at once. One that follows another step within
`STEP_BURST_WINDOW` seconds belongs to a burst: its item plays once no further step came in for
`STEP_DEBOUNCE` seconds, so the player does not get the items a user steps past. The queue ignores
its player's updates until the item plays, and the time until then does not count as played.

A step is not final until its item plays (`QueueStep`). A further step cancels the start of the one
before it, rather than wait for a slow player to get through it. A stop and a pause drop the step,
also while its item starts: the queue halts at the start of that item, and as its player still plays
the item before it, or nothing, such a pause is always a stop that stands in for one. The queue
ignores its player's updates until the player has stopped, for at most `PLAYBACK_STOP_TIMEOUT`
seconds, or it would go back to the item before it. A player that was sent an item (`start_sent_at`)
but reports to be idle is stopped once it reports to play that item, or after
`PLAYBACK_START_TIMEOUT` seconds, as a stop would pass it by before that. Media that starts to play,
a play, a seek and another source take the place of a step (`_in_place_of_step`): they drop it, and
a play and a seek act on the item it moved to. The queue stays in the transition to that item until
one of them starts something. When none does, as for a seek that is refused, or when the step itself
gives up on a busy player, the queue follows its player again. Media that is only enqueued (*add*,
*next*, *replace next*) leaves a step in place, and a clear stops the queue, also when it is idle
and only about to play the item of a step.

A start that still loads what it plays (`LoadingStart`) is not final either, as nothing of it went
to the player yet. That is the lookup of what a play request plays, and then the load of the item
to start at, which waits for the audio of a music service. A stop, a pause, a power off, a next or
previous that has an item to go to, other media or another item that is played, another source, and
a queue that moves to the player take its place at once, and it ends when the player is detached.
The command it belonged to ends without an error (`StartDropped`). During the lookup the queue has
not changed yet, and the command acts on what the queue plays. During the load the queue moves to
the item, as for a step that is dropped, and the command acts on that: a stop and a pause halt the
queue at the position the item was to start at, and a next goes on from it. A next that has no item
to go to waits for a request that adds items and goes to those. It does nothing for a request that
plays, as it is not meant for the new items. A play, a resume and a seek wait for the start, as they
play the same item, and so does what the server plays on by itself.

A command that can start playback (`PlayAction`) is known from its arrival, by the players it can
start playback on, so it also gives way while it still looks something up or waits for its turn.
Another player that it only stops, such as the one whose stream slot it takes over, is none of
those. A command takes the place of those that arrived before it, never of a later one: of two picks
the last one plays, however long their lookups take. Only a play, a resume, a seek, a next and a
previous leave a start that still waits in place. A request that only enqueues its media starts
nothing and is never dropped. One without an option does what the default for its media type says.
Its media names that type, so it is known from its arrival as well whether it starts something, and
on which queue. The player is only powered on, and the access to a group only asked for, once an
item is found. Only a request that mixes types or plays a plain url has to wait for the lookup of
its first item. Until then it gives way like one that plays (`RequestDropped`), and when it turns
out to only enqueue, its media still goes in, behind the command that took its place. Filling the
managed pool of a queue that becomes dynamic is not broken off, as the queue has its new sources by
then: the request goes on to the end of that, and then starts nothing.

Background and delayed work — the step of a next or previous, the preload and handover of the next
item, the preparation of its audio buffer, the dynamic and Autoplay refills, the end-of-queue
check, and the resume after a flow stream ran out — is dispatched as tasks or timers rather than
run inline. A stop and a player removal cancel the work that would hand the player audio (the
pending step, the preload, the handover and the buffer preparation), so it cannot enqueue after
the queue stopped; the refills only add items, and the end-of-queue check and the flow resume check
the queue's state themselves before they play anything. Smart Fades ordering computes its order in
a worker thread.

## Player-to-Queue State Reconciliation

The controller consumes player lifecycle and per-update callbacks to keep the queue model in sync
with reality. From what the player reports it determines whether the queue is active or inactive,
derives the current index and item, and recomputes elapsed time (bridging media-time against
stream-time). It diffs the incoming state against the previous-state snapshot to detect transitions
— a track played to completion on idle, the end of the queue — and emits queue and time events.

A live stream whose provider updates its own now-playing info (`stream_metadata_update_callback`)
is refreshed on that provider's interval while the queue plays it, whatever the player reports: the
track of a station is its own clock, so a player that reports no position for the stream cannot
freeze it. A refresh that changes what clients show emits a queue update, which also carries the
change to the player's own media.

**Flow mode** is the special case here: instead of one stream per track, the whole queue is a
single continuous stream of concatenated items, so the player's cumulative stream index and
position must be mapped back to a per-track index and per-track elapsed time. A track that repeats
is in that stream once per pass, and each pass keeps a position of its own. A position past the
end of a stream that was streamed to its end stays at the end of its last item. A device can play
on while its protocol is detached and come back without a position, such as a Home Assistant media
player after a restart of Home Assistant: the queue then counts on from the position it had, while
the player is not paused.

Outside flow mode the player reports the time of its play of the current item, which is added to
the position that play started at (`current_play_start`). A next item that its player already
fetched, with the fade out of the item before it, starts where that fade left it, also when the
queue loads it again (`StreamsController.start_after_fade`). A track that repeats itself shares its
stream details between its plays, and the next play loads (or a fade into it starts) while the
play before it runs on: the queue keeps the start of that play (`running_play`) until the player
counts back from its last seconds, or reports a time past the end of the track. After a seek
within that play, the queue waits for the player to report the position the seek went to, 10
seconds at most, before it takes a report for that count back: until then a report can still be
from before the seek.

The position of a queue is good to about a second: it counts from the moment the player was asked to
play, and only follows a report that is more than a second off. What has to match the sound asks for
where the player itself says it is in the item that plays (`reported_position`).

A queue whose player goes idle on its last item, with that item played (or, in flow mode,
streamed) to its end, is taken for ended 5 seconds later, unless it plays again by then: it is
refilled from its dynamic source when it has one, and marked as ended otherwise. A pause or a
stop is never that end. A queue whose playback a command halted (`halted_by_command`: set by a
pause and by the common stop handler) keeps its place until it plays again, also when the
command left its player idle (a player without a pause of its own is stopped, and shows as paused
until the pause timeout, and a paused player is stopped once the pause timeout passes). Only the
stop of a sleep timer that waited for the end of an item or a chapter ends the queue, at that
point; a timer that runs out mid-track stops the queue like any other stop. The flag is cleared
when the queue is seen playing, when its paused player is told to play on or when a play action
starts a stream session, taken back by a pause or a stop that fails, and reset when the queue is
cleared or marked as ended.

That check runs in a task of its own, holds no lock, and belongs to the playback that went idle:
it remembers the stream session the queue was last seen playing. After every wait (each of its
five rounds, the fetch of the dynamic source) it first waits for the command that holds the
player's playback lock, and then gives up when the queue is not idle or a play started since:
another stream session started last (`started_session_id`), also while its player does not
report yet that it plays and when a stop ended it before that. So it never refills, restarts or
ends a queue on behalf of a playback that is no longer its last. It also gives up when the
player is still held at the timeout of that lock.

What happens when a queue's player goes idle on an item that has a next one follows the playback
method of the protocol the queue plays through (`get_playback_protocol`, the protocol of the
leader for a sync group; a sync group without a leader is left as it is):

- **Queued on the player** (`PlaybackMethod.PLAYER_QUEUE`): the player was handed that next item
  ahead of time and plays it by itself, so the queue leaves it as it is. A protocol whose players
  may stop there instead sets `PlayerProtocol.end_of_item_advance_delay` (DLNA does: a renderer
  can refuse its next track, or stop at the end of one): its player gets that many seconds to play
  on, and the queue then starts the next item on it.
- **Track by track** (`PlaybackMethod.TRACK_BY_TRACK`): the player is handed no next item, so the
  queue starts it, after `TRACK_BY_TRACK_ADVANCE_DELAY`: a command given at that moment (a skip, a
  stop) gets the player first. A protocol whose player asks for each next item itself
  (`PlayerProtocol.requests_next_item`, such as the MSX bridge) is left alone. Every protocol
  offers this method (`PlayerProtocol.playback_methods`) unless it leaves it out: one that gets a
  queue as one stream pushed to it (AirPlay, Sendspin, Snapcast, a universal group), and one that
  moves on by itself or cannot report the end of an item (Sonos S2, Samsung WAM, AmpliPi, Alexa).
- **Continuous stream**: the stream has no item ends of its own.

The step is for the end of an item only: all of the item's audio went out to the player in that
stream session (`StreamsController.served_to_end`), and the last position the queue saw while it
played lies within `END_OF_ITEM_MARGIN` seconds of the item's length. A stop made on the player
itself in those last seconds cannot be told from that end. The step leaves alone a queue halted by
a command, the stop of a sleep timer, a queue in flow mode, an item without an end (radio, a live
source), a queue that is not the active source of its player, a member of a group and a player that
is switched off. Like the check above it runs in a task of its own, waits for the command that
holds the player's playback lock, and gives up when the queue is not idle any more, moved to
another item or started another stream session.

A sleep timer to the end of an item or chapter (`sleep_timer.py`) stops the queue once its player
reports that point, runs out of audio there or moves on from it. A player that was handed its
next item ahead of time starts that item on its own at the end of the target, and the queue
cannot take it back. When the target ends with its item, such a player is stopped
`SLEEP_TIMER_STOP_LEAD` seconds before that end instead, timed again on every report while the
target plays; the stop when it reports the next item stays as the fallback.

While an announcement plays on the queue's player, the queue ignores that player's updates. A
playing queue the announcement interrupts (`hold_for_announcement`) keeps the position it was at
(`announcement_position`), which a pause, a stop or a snapshot meanwhile reads as its position,
until it plays again. `release_after_announcement` lets the queue follow its player again; how
the player controller restores what played is described under Announcements in
[the players README](../players/README.md#sleep-timer-announcements-and-audio-sources).

When a player loses a flow stream, or the stream of a radio station or live item, the streams
controller asks the queue to restart where it plays now (`restart_lost_flow_stream`; when a
stream counts as lost is described in
[A Request for a Queue Stream](../streams/README.md#a-request-for-a-queue-stream)). A session
restarts once, and a queue at most `LOST_FLOW_RESTART_LIMIT` times within
`LOST_FLOW_RESTART_WINDOW` seconds; a queue halted by a command, a step or start that has not
played yet, a fully generated flow stream, an item whose audio already went out in full and a
player switched off at its power control do not restart. The restart waits for the playback lock and gives up when a command went first.

When a player asks again for a radio item whose audio already went out to it in full in the
session, such as a station whose source ended, the streams controller refuses the request and asks
the queue to move past the item (`move_past_ended_item`). The queue starts the next item, or stops
the player when there is none: the item stays the current one and the queue is not ended, as a
station can be played again. Repeated requests share one move. The move waits for the playback
lock and gives up when a command went first, a step or start has not played yet, or the queue
moved to another item or session.

A queue stops once `SOURCE_FAILURE_LIMIT` of its items in a row got no audio from their source
(`report_source_failure`) without audio of an item reaching the player in between, so it does not
run on through its items while a music service or the network is down. The stop waits for the
playback lock and gives up when a command took the queue over meanwhile.

A seek in the item the queue plays goes to the player itself when that item went out to it as a
file or an HLS stream with its length (`StreamsController.sent_in_parts`) that holds the position,
the player plays or holds the item, and the protocol that renders it (that of the leader for a
sync group) can seek in it now (`PlayerProtocol.can_seek_in_file`). The playback session goes on
and the queue follows the position the player reports, as after a seek made on the player itself;
whether a paused player stays paused at the new position or plays on depends on the device. Every
other seek starts a new playback at the position, which also starts a paused queue.

Data flow: player state → diff against the previous snapshot → updated `PlayerQueue` fields →
signalled events + cache write.

## Look-Ahead and Buffering

To make playback gapless and to support crossfades, the controller anticipates the upcoming item:
it computes the next index, pre-resolves that item's stream details via the Streams Controller, and
hands the next item to the player ahead of time, once the player starts fetching the current one.
A flow stream has none to hand over, and a player that plays track by track
(`PlaybackMethod.TRACK_BY_TRACK`, read from the protocol the queue plays through) gets its next
item once the current one ended. Warming the *next track's* audio buffer is not part of this
enqueue path — it is triggered by the Streams Controller near the end of the streamed track, or
once a realtime source delivered all of its audio, via a callback into the queue controller, and
always targets the item after the streamed one.

Loading the next item marks each item that fails as unavailable and tries the one after it;
looking up the next item passes over unavailable items. Both stop `_NEXT_ITEM_LOOKAHEAD` items after
the current one, so the handover finds the item the load settled on. A handover that finds no
playable item after the current one hands nothing over and logs why.

A player that can replace the next item it was handed (`replaces_enqueued_media` in the players
controller) keeps it replaceable until `NEXT_ITEM_REPLACE_MARGIN` seconds before it plays, unless
a fade already goes into it or the queue plays a flow stream: until then an edit of the queue can
still change what follows. What the player holds is the item it plays and, once the next item
handed to it can no longer be replaced, that next item too (`committed_index`); clients may move or
remove only the items after it (`PlayerQueue.last_locked_index`), and a move or a removal of a
locked item is refused with an error. A stopped queue, also one whose player stopped for its
pause, plays on from its current item and locks up to that item; a queue that played to its end
locks nothing.

A start loads its item first. An item that can not be loaded is skipped for the next one, up to
`_MAX_LOAD_ATTEMPTS` items, and a dynamic queue that runs out meanwhile is refilled once; an item
that is not found is marked unavailable. A provider at its stream limit or asking to back off,
and a radio station that refuses the stream, fail the start instead, as the item itself is
playable.

Buffers and crossfade data are released when the queue stops or is cleared, or its player refuses
a start; what the queue moves away from while it plays goes when it leaves the queue's scope
(below). Every buffer records the session that claimed it, and a stop leaves alone only what the
session playing *now* claimed, so playback that restarted before the stop got that far keeps its
audio. Everything else goes, including what sessions that ended earlier left behind: sessions
rotate without a stop, so a claim that is no longer current marks audio nobody will come back for.
A clear or a replace drops the items themselves, so all of their audio goes with them.

When the protocol that plays the queue is detached, its audio is released at once, so a device that
is gone does not hold a stream slot. It is kept when the provider of the protocol unloads (a restart
of Home Assistant, a changed setting) while the device still has a request open for the stream of
the session: only the control of the device is gone, and it plays on. What is left once that request
ends goes with the next playback session, or after 5 minutes without a reader.

A buffer that still fills holds one of its provider's stream slots. Who uses a buffer, and how a
stream claims the item it decided to play from before it has any of the item's audio, is described
in [Buffer Lifecycle](../streams/README.md#buffer-lifecycle) in the streams README. A claim holds
its item only for the playback session its stream is part of: once the queue stopped or started
over, or moved to another player that starts it again (in a session of its own), a stream that is
still open from before holds nothing of the playback that followed.
The buffer such a stream still reads keeps it as a user. A queue keeps the
audio that is in its scope and gives the rest up. A buffer is in scope while a stream reads it or
holds it to read it. Otherwise it is in scope while it is still the buffer of its item and that item
is one the queue plays now or next (`plays_now_or_next`: the item the queue is on, the item its
player has started fetching, and the item that follows either of them), one a stream of the queue's
session claims, or the item right before the one its player fetches, once all of its audio has
arrived. A queue without a playback session has no scope, and no audio is made for it. Whoever only
waits for the first audio of a buffer, as the preparation of the next track does, does not keep it,
and a preparation that is cancelled does not take it along: the buffer stays while it is in scope.
A buffer that is out of scope gives its audio up, whether its source still fills or has delivered
everything, and whether or not its provider has a slot to spare; whoever waits for it gets no audio.
The queue asks its buffers whenever its scope can change: when a session starts or ends, when its
items change (an edit, a load, a dynamic queue that rebuilds its upcoming tracks), when its player
fetches another item or reports another one as playing, when a fade takes the next track, when the
repeat mode or the sleep timer target changes, and before it gets audio for an item. A buffer is
also asked when a user leaves it, when the claim on its item ends, when another buffer takes its
place on the item, and when a track asks the provider for a slot and none is free. The queue is
asked once more before audio is made: before a buffer is created, before a source in an unknown
format is probed, and when the source gets its slot, so a track that left the scope during one of
those waits is not fetched. From the moment a buffer is told to give its audio up it is no longer
valid, so nobody takes it while its source unwinds: whoever wants that item's audio after that gets
a buffer of its own, through the provider's slots like any other. So a prepared track that a queue
change moved away from the head or took off the queue gives up its audio and its slot at that
change, while a track that is in use or about to play keeps both. The releases of a stop, a clear, a
replace and the start of an item do not ask for users or claims.

A source that delivers at playback pace holds its provider's slot for as long as its track plays.
When such a source gives the slot back and the playback session of its queue goes on with that
provider, the slot stays reserved for that queue for a few seconds, and the queue's next source
takes it at once. The queue goes on with a provider when the track its player fetches or a start is
loading, the track after it, or a track a stream of that session claims still gets audio from there:
a track without audio, with audio that still arrives, or without a source yet when that provider is
one the stream details could take it from (the same compatible accounts, without a copy that account
no longer finds). The track the source was for only counts once its buffer was taken off it (a seek, a
restart, a replace), so not after it delivered everything or broke off; a track that repeats itself
and is longer than its buffer keeps is therefore not covered. So a queue that moves to its next
track, skips, seeks or replaces its tracks does not lose its stream to a queue that asks in that
moment.

A source paced by playback (`AudioBuffer.paced_by_playback`) keeps its slot for about as long as
its item plays: a realtime source, and a source whose buffer filled up, which from then on only goes
on as fast as its audio is read (a track longer than the buffer, or the next track prepared ahead of
time). A start on another queue that such playback stands in the way of is refused at once rather
than waiting its budget out. A source that still fills its buffer either gives its slot back within
seconds or fills up, so a start waits in line for one of the two.

A reservation refuses nobody: to every other taker the slot is only busy that much longer. A preview
waits within its budget. A track that needs the slot as its last resort (a start on another queue, a
track prepared ahead of time) while it is open who keeps the slot (it is reserved for another queue,
another queue's realtime source has it and no audio yet, or another queue's source still fills its
buffer) waits in the provider's line, in the order it asked, within its budget. It looks again each
time a source takes a slot or a holder gets its first audio or fills its buffer up: once a source of
another queue that is paced by playback holds the slot with audio the start is refused, naming the
player to a user who may control it, and the source of a queue that gives its slot up (a paused
one, or one that borrows the account, see below) hands it over once it got its audio, as at any
other moment. A source that is being given up holds nothing here. When the slot comes free for the
start it stays reserved for its queue, so its source takes it next, unless the queue no longer wants
that track or its consumer is gone: then it goes on to whoever waits next.

Nothing is reserved after the last track of a queue, when the tracks the queue goes on with come
from another provider, for a source that loads ahead of playback, for a queue that is paused or was
told to pause or stop (`halted_by_command`), or without a session. A play action of the queue (a
skip, a seek, a resume, a replace, a "play now") keeps its stream until it ends, though its player
still reports the pause until the new track plays: it keeps its reservation, and its slot is not
handed over. A pause during it does not end it, as the action still plays its track; only a next or
previous is called off by a pause. A reservation
ends when its queue is paused outside its own play action (at the pause command, and at a pause its
player reports by itself), when its session ends, when a start goes to tracks of another provider,
and when a start has loaded its track without using it.

A paused queue keeps its session and its buffers until the pause watcher stops it once the
configured pause timeout passes (30 seconds by default, at most 4 minutes, so before an unread
buffer releases its audio). That goes for a pause command and for a pause its player reports by
itself while it plays the queue's stream, not for another source paused on the player. The
watcher leaves the queue alone while a command still waits for players to start up before it
acts on the player of the queue, and counts again from the end of that wait: only then can a
pause outlast the buffer. A queue on a player without a pause of its own ends its session at the
pause instead. The player shows as paused (`Player.fake_paused`) until the pause timeout of the
player controller ends that, the queue keeps the position of the pause meanwhile, whatever the
stopped player reports, and play starts it again from there. When playback on another queue finds
no free provider stream slot and one of those buffers holds one, the paused queue is stopped right
away, when the user who starts may control its player. It resumes later from where it was paused,
with a new source stream. Preparing the next track ahead of time never stops a paused queue. A
player that could not be told to stop still shows paused on a stream its queue has ended, so play
starts the queue again there rather than unpausing the player.

The owner of a streaming account goes first. When playback for the user who owns the account finds
no free slot of it, and a queue that plays it for someone else (another user, a guest, or anonymous
playback) holds the slot with a source paced by playback, that queue gives way, whether
or not the owner may control its player. It is stopped, and once the slot is kept for the owner's
queue it resumes where it was on another source its own playback user may use that has a free
slot; without one it stays stopped at its position. A play command of the owner is not refused over
such a queue. Playback for the owner on another player never gives way, and preparing the next
track ahead of time never makes a queue give way.

An account that allows one stream at a time has a take-over setting (`take_over_playback`, off
by default, shown only for such an account). With it off, a start is refused while another queue's
source paced by playback holds the slot, and the apps ask the user whether to stop that player.
With it on, a start that a command asked for (an app, the API, Home Assistant, a player's own
buttons) stops that queue instead, when the user who starts may control its player (for a
player's own buttons, the user the queue plays for); otherwise it is refused as before. Anonymous
playback, such as a Music Quiz round, never stops another player.
This is the last resort: another account of the item that has a free slot plays it first, and the
holder must have audio before it is stopped. The stopped queue keeps its items and position, and is
not resumed on another source. A play command is not refused early over such a queue. Playback the
server continues by itself (`continues_playback`: the next track of a queue that played out, a
restart that applies a changed setting or follows a stall, a next or previous step, the resume after
an announcement, a voice request, a calibration, a room correction measurement or a regroup) and a
player that fetches the stream of the next track never stop another queue: a command that regroups
players asks for no start.

Data flow: current index → next-item computation → stream-detail resolution → player enqueue-next.
(Next-track audio-buffer warming is driven separately by the streams pipeline, relative to the
streamed item.)

## Endless Mix, Dynamic Sources and Autoplay

When a queue has one or more dynamic sources (its `sources`) or Autoplay on, the controller keeps
it topped up as it nears its end by fetching additional tracks and appending them as new
`QueueItem`s. A dynamic source supplies its own on-demand feed of tracks: a dynamic playlist, such
as an Endless Mix (a playlist of the `radio_playlist` provider), or a provider station. The
deprecated `radio_mode` argument of `play_media` is translated into Endless Mix playlists.

Two refill paths share the same "running low" trigger:

- A queue with **dynamic sources** is kept as a small bounded **managed pool** (`managed_pool.py`).
  Each source contributes candidates by its fill mode — a dynamic playlist or station yields its
  own self-managing batch (`DYNAMIC`), while a finite item mixed into the pool rotates its own
  unplayed tracks (`TRACKS`). Each top-up apportions slots across the sources by weight and
  recency-gates every candidate, falling back to the least recently played candidates when the
  gate leaves nothing. A dynamic batch is offered least-recently-played first with recently-heard
  artists nudged back, while a finite source keeps its own order. The assembled batch is then
  best-effort spaced so adjacent tracks avoid sharing an artist (seam-aware against the current
  tail). A finite item added once offers its tracks heard within the song window after its fresh
  ones (never one played within the duplicate gap), so a small playlist keeps its share next to an
  endless source. Once all of its tracks are on the queue, a finite item added once leaves the
  sources, while one added more than once starts over, its songs returning after the duplicate
  gap. A finite item also leaves the sources when it has no tracks (an emptied playlist), or once
  a loaded service the queue's user may play it from no longer finds it (or that user may play it
  from none); when its fetch fails (its service throttled, unreachable or not loaded) it stays and
  is fetched again on the next top-up. A used-up item stays listed in `sources`, behind
  the others, while the current or an upcoming item comes from it; the queue persists these items
  (`retired_source_items`) and a snapshot or a move to another player keeps them with its sources.
  Adding a used-up item again meanwhile counts as adding it more than once.
- **Autoplay** is the single "keep going" switch; what it appends is dispatched on the media type of
  the queue's last item, since that is the item the appended ones follow. Music continues with the
  configured mode: similar tracks (seeded from the enqueued items), an infinite library mix
  (genre-biased, least-played), a chosen playlist, similar artists, or an automatic mode that tries
  similar first and falls back to the library mix. The similar artists mode plays an artist similar
  to the last track's artist that has no track in the queue yet, the same way as playing that
  artist, with its tracks mixed unless it plays its albums. The mode is set per queue or follows
  the global one, and the playlist comes from the
  same level as the mode. `autoplay.py` resolves the mode and fetches the library, playlist and
  similar-artist candidates; `queue_loader.py` dispatches on it and fetches the similar tracks. A
  batch of the similar, library, playlist or automatic mode is recency-gated like the pool; the
  similar artists mode is not. A batch is appended in the order it was fetched. A podcast
  episode or audiobook instead continues with its own successor — the next episode of the podcast,
  the next book in the collection — resolved by `media_resolver.py`, and simply ends the queue when
  there is none. Radio stations and live sources have no natural end and a sound effect is a
  one-off, so Autoplay does not apply to them at all.

Every item Autoplay appends is marked `added_by_autoplay`, so clients can show Autoplay's picks
apart from the user's own; the items of a dynamic source are not marked, as there the mix is what
the user chose. What the user picks plays before Autoplay's picks: an *add* goes in front of the
first Autoplay item still to play (on a shuffled queue it mixes only among the user's own
upcoming items) and a *play next* lands right behind what the player holds, while a refill
appends at the end. An Autoplay item the player already holds stays where it is. Moving an item
makes it the user's: the move drops its mark, and a move to the end puts it behind the user's own
items, in front of Autoplay's. Switching Autoplay off removes its items still to play, the way
turning repeat on does. Switching shuffle on keeps the Autoplay items behind the user's own (see
[Invariants](#invariants)).

A queue that still goes idle at its last item is refilled once from its most recently added
dynamic source (or one it was enqueued from), outside the pool: one fetch of that source, without
the recency gate or the weights, with that source as the origin of its tracks, after which it plays
on (see [Player-to-Queue State Reconciliation](#player-to-queue-state-reconciliation)).

Every refill runs as the queue's owner, except the next episode or book, which runs as the user of
the item it follows. The pool's dynamic batches, the Autoplay batches and the refill at the last
item leave out the tracks that user disliked, by track, album, artist or genre, and the library
mix also keeps their disliked genres out of its genre bias; a finite source the user added is never
filtered.

An enqueue that makes a queue dynamic, or replaces the sources of one, rebuilds the upcoming tail:
what the player holds or has asked for stays, the rest makes way for a fresh pool over all sources;
a *replace* rebuilds the whole queue. On a queue that already is dynamic, an add (or a play next of
another dynamic source) drops nothing.
The item becomes one more source, and only that source is fetched: its share of the pool target (by
how often it was added, against all of the queue's sources) is mixed in at random places among the
upcoming items, in its own order, so each add grows the upcoming list by that share and the top-ups
only refill it once it runs low. A play next of anything else does not become a source: its tracks
go right behind what the player holds, as a block, as on any other queue. The queue remembers those
play-next picks, so what an add mixes in goes behind the ones still upcoming, and a
linear queue that an add or a play next makes dynamic keeps them in front of its new pool.

A rebuild that starts playback (a *play* or *replace*) does not wait out a music service's rate
limit (`without_rate_limit_waits`): a lookup the service rate limits fails at once, and playback
starts with the tracks the batch got without it (for an Endless Mix of a track, at worst that track
alone). A batch that comes back empty, such as a mix of the track that already plays, is fetched
once more and waits the limit out, so the play still starts. The service stays held back for every
other caller, and the refills that follow wait the limit out as usual.

Repeat ONE/ALL temporarily masks the effective Autoplay flag off, and switching Autoplay on while
repeat is on is refused. The queue keeps its saved Autoplay preference — either a pinned per-queue
override or the current global default — so turning repeat back off restores that preference
instead of changing it. Turning repeat on removes the Autoplay items still to play, as a user
delete would, so they do not loop along: the current item, what the player holds and what played
stay. A dynamic queue plays with shuffle on and repeat off, and both are locked while it is
dynamic; it keeps its own refill behaviour.

Data flow: dynamic `sources` → managed pool (per-source fetch + weighted, recency-gated allocation)
→ appended `QueueItem`s; Autoplay flag → media-type dispatch → `Autoplay` (mode-based selection) or
the next episode/book → appended `QueueItem`s.

## Smart Shuffle and Smart Fades Ordering

When Smart crossfade is active and plans its transitions from the analysis of the tracks
(`StreamsController.plans_smart_fades()`), Smart Shuffle uses the analysis Smart Fades already has
to improve the order of upcoming tracks. There is no separate setting for it. Recency stays in
charge and no new tracks are selected.

On a queue without dynamic sources, MA leaves the current/buffered part of the queue alone and
reorders only the future part it already considers safe to move, one batch of
`SMART_FADE_ORDERING_BATCH` tracks at a time (the size of a dynamic refill batch). A shuffle orders
the first batch inside its recency tiers. When playback gets close to the last ordered track, the
next batch is ordered in the background: only its transitions change, items that are not tracks
(such as DJ clips) keep their place, a batch holds either the user's own items or Autoplay's, and
the result is written back only if the queue did not change meanwhile. Tracks only move inside
their batch, so Smart Shuffle keeps deciding which tracks play next: ordering a whole queue at once
favours tracks that already have analysis, which for streaming providers are the tracks played
before. The batch end is saved with the queue; once playback has passed it, the rest of the queue
keeps the regular Smart Shuffle order until the next shuffle. The last fixed track is used as the
starting point.

On a dynamic queue the managed pool picks the refill tracks. Smart Fades ordering then sorts that
accepted batch from the existing queue tail. Both order one batch at a time and consider every
track in it.

No analysis is started for this. Unknown data stays neutral. The score uses tempo, graded Camelot
key affinity and end-to-start RMS energy. These are ranking signals, not filters. A silent outgoing
tail is ignored for the energy part of the score.

Close choices keep some randomness, and Smart Fades still decides the actual transition.

## Track Resolution

Non-track media must be expanded into the actual tracks, episodes or books to enqueue
(`media_resolver.py`). Each source type (artist, album, genre, playlist, podcast, podcast episode,
audiobook, audiobook collection, finite radio station, browse folder) resolves into a concrete
list, applying the configured selection rules (e.g. top tracks vs library tracks), resolving
library-versus-provider variants, and optionally ordering the result. A podcast episode resolves to
itself with its resume point, an audiobook collection to its first book that is not finished, and
an author or narrator to their audiobooks. The controller builds the `PlayerMedia` payload handed
to the player from the queue item (`player_media_from_queue_item`), using the Metadata Controller
for images.

A queue item can be hidden (`set_shown_as`), as the Music Quiz does with a song people still have to
guess. Everything that shows the item then shows the given title and the Music Assistant logo: the
`PlayerMedia` handed to the player, the player's `current_media`, the titles in the stream and the
metadata a provider builds from the queue item itself. The title sits in the item's
`extra_attributes`, so code that shows a queue item on a device reads it with
`helpers.player.get_shown_as`. The queue list and the play history keep the real item. Showing it
again updates the player state; a player that only takes metadata when it loads an item keeps the
hidden title until its next item. A restart shows every item again.

Data flow: media item → Music controller lookups → `Track`/`QueueItem` list; queue item → Metadata
controller → `PlayerMedia`.

A track known only by an external id (a MusicBrainz recording id or an ISRC, its `provider`
set to `external`) is the exception. It goes onto the queue as it is and is looked up on the
music providers only when the queue loads it, or when a player asks for its stream, on the
music sources the queue's stream may use. A list of such tracks then costs a lookup per
track that is reached, never one per track of the list for a single play request. Until it is
looked up it is on no music source: it still counts as enqueueable
(`helpers.can_be_enqueued`) and seeds no similar-tracks refill; saving the queue as a playlist
looks it up then. A track found by its recording id is stored outside the library under that id
(see the music controller README), so the queue plays that database row, and a later play of the
same recording loads it without a lookup.

A playlist entry its own service lists but can not play (every copy flagged unavailable, as a
region-blocked track or every catalogue track on a free iHeartRadio account) goes onto the queue
only when it may play from elsewhere (`ResolvedItem.look_up_when_played`): the library has a copy
of the same song the playback user can play, or a streaming service the streams controller would
search for it at stream time has not recently found nothing for it (see its README). The enqueue
check reads no music service, only the library and the remembered misses, and looks at the same
service accounts that search would use. When the queue loads such an entry, a database row the
track already has is used as for any track, else that library copy is swapped in; otherwise the
streams controller searches for it when it selects the stream. An entry whose service is merely
unreachable, or that every service it would be searched on had no match for, is left out. Radio
seeds, autoplay and the managed pool leave all such entries out.

## Queue Item Origin

Every queue item records where it was played from in `QueueItem.origin`: the container (album,
playlist, podcast, folder, ...) as an `ItemMapping`, and the copy that container listed for the
item as a `(provider_instance, item_id)` pair, the pin. When the Streams Controller picks the copy
to stream, the pinned one comes first, so an album, playlist or folder plays from its own source
rather than from the best copy elsewhere (the streams README describes the full order and the
settings that change it).

The origin is captured at enqueue time, as the container is expanded: `MediaResolver` returns a
`ResolvedItem(item, origin)` for every item it resolves, and `build_queue_item` stores the origin
on the queue item. `_load_item` keeps it when it swaps in the full library track. The pins follow
these rules (`helpers.origin_for` for a container's entries, `MediaResolver` for folders, albums
and items played on their own):

- A playlist or podcast pins each entry to its own provider copy, and so does a dynamic source
  for the tracks it adds once the queue has run out. A library item names no copy and an entry of
  a builtin (Music Assistant) playlist an arbitrary one, so neither is pinned; the container is
  still recorded.
- A folder pins each file it lists, and a library track standing in for a file to its copy under
  that folder. An album folder, or a disc subfolder of one, records the library album as its
  container, so it plays with album loudness like the album itself. An album inside a played
  folder (an album folder below it, or an album a folder lists) plays as part of the folder it
  sits in: its tracks keep their pins but record that folder.
- An artist, a genre or a finite radio station records itself without pinning anything.
- A track the managed pool mixes in records the source it was picked from, pinned by the rules
  above (an album to the copy it lists); a track added as a source has no origin.
- An audiobook or podcast episode played on its own is pinned to the copy it was started from, so
  its progress and resume stay on that account. A single track played on its own has no origin,
  unless the play request asks for its copy.

**A copy the play request asks for.** With `pin_source` on `play_media`, a track, a radio station
or an album plays from the copy the request names. Without it, a provider uri only says which
item to play. The copy is read from the request itself (`QueueLoader._played_copy`), as the library
item the request resolves to names none; a request for a library item therefore asks for no copy.
The queue item is pinned to it, on the account that serves the playback user, and marked
`source_pinned` in its `extra_attributes`. That mark makes the pin hold in every source mode and
against the upgrade threshold, where the pin of a container is a preference. The other copies stay
behind it, for when its source is unavailable or has no free stream slot. Playlists, artists,
genres, podcasts and folders ignore the argument. The managed pool does not carry it either: media
that is only added as a source of a dynamic queue, or that the pool picks up when its queue turns
dynamic, is mixed in from the automatic choice. A play-next item is inserted literally and keeps it.

A track played from an album, or from the album's own folder, plays as part of that album: it
uses the album loudness, and it is not crossfaded into the next track played from the same album
unless the streams setting `allow_crossfade_same_album` is on. The first of those tracks to play to
the end counts the album as played, once until the album is played again. A track the managed
pool mixes in from an album is marked `mixed_in` in its `extra_attributes` and plays on its own,
also once the queue is no longer a mix: it gets neither the album loudness nor the album play
(`helpers.played_as_part_of_album`).

**Album source.** An album plays all of its tracks from one source. `_resolve_album` asks the Music
Controller for the album's `playback_listing` (which entry each source lists for each track),
keeps the sources the playback user may play from, and lets `select_container_source` (in the
streams controller's `stream_sources.py`) choose one: local sources first in the prefer-local
mode, then the playback user's own accounts, then a source that lists every library track, then
the source with the most copies whose channels fit what the player of the queue plays, then
quality. Assembling the listing links a library track without a copy on one of the album's
streaming services to that service's track with the same ISRC, or the same position and title.
A source can list more than one copy of a track: a library album that is a stereo and a 5.1 folder
on one file source, or an album folder with a FLAC and an MP3 file of each track. It then counts
with, and plays, the copy of each track that ranks first in the stream source selection (see the
streams README): the channels that fit the player of the queue, then the quality. Only the copies
the source lists for this album take part. An album played without its sources' listings (when only
its library tracks are to play) plays the copy with the lowest item id.
Each track is pinned to the chosen source's entry; a track that source lacks plays as the
album lists it. When every track is to be ranked on its own (the `best_quality_per_track` mode) no
source is chosen and nothing is pinned, and a track outside the library plays the best entry any
of the album's sources lists. The source is chosen at enqueue time, so a changed source mode
applies to the albums queued after it; only `best_quality_per_track` also reaches the albums
already queued, as it ignores their pins at playback. The upgrade threshold is applied at
playback, so it reaches them as well. Neither reaches an album whose version was asked for.

**Album version.** A play request that asks for a copy of an album plays that version of it: the
album mapping with that item id, on the named instance or on another account of the same streaming
service. One instance can hold several versions of an album, such as a stereo and a 5.1 folder whose
files are linked to the same library tracks, so the instance alone does not name one. The playback
listing then holds the album's library tracks and that version's tracklist, with that version as
its only source (`playback_listing(version=...)`), which makes it the album source in every mode, and
its entries the only copies to pin. A library track that is not linked to the version's entry, as it
is linked to another version on the same service, plays from that entry: the queue item is the
library track with the entry's copy next to its own, which stay behind it for when the version can
not be played. The item keeps that copy when the library track is loaded again to play it
(`with_requested_copy`). Nothing of that is stored, the library keeps the two versions apart. The
entry is that track when its provider id or ISRC says so, else when it has the track's title, at the
track's position or as the only one of that title. A position alone does not say so, as another
edition can order its tracks differently. The version plays in its own order: a library track it has
is listed at the version's disc and track number. Every track the version has is marked
`source_pinned`; a library track it lacks plays as the album lists it, unpinned and unmarked, and a
track outside the library that only another source lists is left out. A version with nothing to play
(its mapping or provider is gone, or the playback user may not use it) is ignored, and the album
chooses its source as above.

An album with nothing to play whose own sources give it, or every track it lists, as unplayable
(a catalogue album on a free account, a region-blocked album) is linked to the same album on
another streaming service (`AlbumsController.link_playable_copy`) and then played from it. The
other streaming services the playback user may play from are searched in turn, their own accounts
first and one account per service, with the strict match the library links albums with; the
first service that has the album wins. While the provider proxy is active, the albums MusicBrainz
links the album's release to (for a library album also those of its release group's single digital
edition) are tried first, read from the proxy's aggregate only, so the wait gains no MusicBrainz
request; the search runs when none of them is playable. Its copy is stored as a mapping on the album's database
row (`store_found_copies`), which is created outside the library and without a media item event
for an album that has none, so the album's playback listing lists it from then on and playing the
album again searches nothing. A service found not to have the album is not searched for it again
for a week. A source that is merely not loaded does not count as unplayable, and only an album
played on its own is searched for, never the albums of an artist, genre or folder, nor an album
that plays only its library tracks.

Data flow: media item → `ResolvedItem`s with their origin → `QueueItem.origin` → the pinned copy
first when the stream is selected.

## Play Counting and Resume

The controller decides when a track counts as played and reports it to the Music Controller. Only
an item whose audio actually reached the player (recorded when its first chunk is served) is ever
reported as played or taken as the item the queue ended on, so an item a player merely names from
its own cached copy of the queue is never credited and never ends the queue. An item with a stream
error is not recorded as played, and an item played for less than 5 seconds only when it played to
its end. Plays are de-duplicated using a last-counted-play marker (with album-level handling) so a
track is not double-counted on the end-of-queue idle transition.

A play counts for the user of its queue item: the user whose request put it there, or the user a
refill ran as. Every progress report goes to the music provider that streamed the item (never to
another account of the same service). A report that counts as a play, while the item plays and
once it ended, also goes out as a `MEDIA_ITEM_PLAYED` event; a report after a stream error, of an
item under 5 seconds that did not play to its end, or on resuming from idle or a pause does not.
The scrobbler plugins also receive the reports that do not count as a play, so a track is
announced as now playing on its start rather than at the completion threshold, and its playback
ending is reported before that threshold. A track whose stream failed is never announced as
playing, but the end of its playback is still reported: a display already showing it is told it
stopped rather than left on the failed track until something else plays. While an item is hidden
(`set_shown_as`), the scrobbler plugins hear of it only once it no longer plays and counts as fully
played. The controller also computes and applies resume positions for audiobooks and podcast
episodes; a finished one starts over from the beginning.

Listening time is wall-clock time, kept only for audiobooks, podcasts and radio
(`listening_session`). A session runs while the queue plays one book, one station, or episodes of
one podcast, for one user, and counts only items whose audio reached the player. A session
ends at every full UTC hour, so the statistics count its time in the hour it played in. It is
written to `listening_sessions` every report interval and when it ends, once it holds a second of
playing. A gap between two player updates counts for at most the report interval plus 5 seconds,
so an offline player or a clock set back adds no time. The session moves with the queue to another
player.

Data flow: playback-progress reports / idle transitions → should-count decision → record play count;
resume-position lookups → seek/resume.

## Module Layout

```
player_queues/
├── __init__.py     # package entry point; documents purpose + loose coupling; re-exports PlayerQueuesController
├── controller.py   # PlayerQueuesController(QueueLoaderMixin, PlaybackTrackerMixin, StreamFeederMixin,
│                   #   StreamEndMixin, QueueSleepTimerMixin, StreamSlotsMixin): the public face —
│                   #   in-memory state, the API commands and inter-controller event hooks, the core
│                   #   load/items/signal-update/persistence primitives and transport commands
│                   #   (starting an item, seek, pause watcher); the mixins below carry the loading/
│                   #   tracking/feeding/stream-end/sleep timer/stream slot logic, the stateful helper
│                   #   services the rest
├── base.py         # _PlayerQueuesBase(CoreController): the shared base the six logic mixins extend;
│                   #   declares the per-queue state, the helper services and the core-op signatures
│                   #   so each mixin type-checks on its own
├── config.py       # the config entries: the global defaults of the core module and the per-queue
│                   #   settings that follow or override them
├── constants.py    # config keys and default values, the artist order, the media types that switch
│                   #   shuffle off, managed-pool and Smart Fades batch sizes, the cache categories and
│                   #   format version, and the timing margins of playback tracking
├── autoplay.py     # Autoplay + AutoplayMode: resolves a queue's Autoplay mode and fetches the
│                   #   library, playlist and similar-artist candidates
├── smart_shuffle.py # SmartShuffle: recency-aware, well-spaced ordering of the upcoming items
├── smart_fade_ordering.py # stored-analysis-only local transition ordering shared by queue modes
├── managed_pool.py # ManagedPool: bounded dynamic-source pool, topped up + recency-gated, with
│                   #   finite sources materialized to play through once (or over again when
│                   #   added more than once)
├── media_resolver.py # MediaResolver: resolves source media items (artist/album/genre/playlist/
│                   #   audiobook/podcast/browse folder) into the concrete tracks to enqueue, chooses
│                   #   the source of an album, plus the successor (next episode/book) of an item that
│                   #   finished playing
├── queue_loader.py # QueueLoaderMixin: applies the enqueue option, loads single items, next-index,
│                   #   and the dynamic/Autoplay queue refills
├── playback_tracker.py # PlaybackTrackerMixin: reconciles queue state from player updates, end-of-
│                   #   queue and end-of-item steps, playback-progress reporting + user-initiated/
│                   #   album-credit play-counting
├── stream_feeder.py # StreamFeederMixin: enqueues the next item on the player and preloads/prepares
│                   #   its audio buffer
├── stream_end.py   # StreamEndMixin: the queue's side of the end or loss of its stream — resumes a
│                   #   queue that got new items after its flow stream was fully generated, tells a
│                   #   stream that ended from one its player lost, and restarts a queue whose player
│                   #   lost its stream
├── sleep_timer.py  # QueueSleepTimerMixin: the queue's side of a sleep timer that stops at the end of
│                   #   an item or chapter — sets and drops its target, moves it along with what
│                   #   plays, shows it on the player and stops the queue once playback reaches it
├── stream_slots.py # StreamSlotsMixin: the audio a queue holds and the provider stream slots that
│                   #   come with it — keeps a queue's audio buffers on record and releases what left
│                   #   its scope or what a stop or clear leaves behind, stops a queue whose sources
│                   #   keep failing, and keeps, refuses, takes over or gives up a provider's stream
│                   #   slot between queues
├── state.py        # PlayerQueueData: the complete server-side per-queue record (the wire PlayerQueue
│                   #   snapshot + items, source/enqueued media, user, stream-session + runtime fields)
│                   #   and its cache (de)serialization; SleepTimerTarget and QueueSnapshot
├── queue_ids.py    # the queue id that follows from a player id, for a player without a stored
│                   #   config, and the check of the stored links between players and queue ids
├── helpers.py      # stateless utility layer: the previous-state snapshot type, the playback-lock /
│                   #   in-progress-flag decorator, queue item building and origins, and pure helpers
│                   #   (album order, dynamic-source detection, current playback speed, the committed
│                   #   index, interleaving and artist spacing). Never imports the controller; the
│                   #   play-action decorator types it via a local Protocol (_PlayActionHost) to avoid
│                   #   a cycle
├── strings.json    # translations: the module's name and description, the texts of its config
│                   #   entries and its error texts
├── icon.svg        # the module's icon (icon_dark.svg for dark themes)
└── README.md       # this document
```

The package shape follows from `controller.py`'s size: the supporting constants, the config schema
and the stateless helper layer are split into their own modules. The six logic mixins operate on
the controller's own per-queue state directly, over the shared `_PlayerQueuesBase`. The stateful
helper services (`MediaResolver`, `Autoplay`, `SmartShuffle`, `ManagedPool`) are composition objects
instead: each is constructed with the controller and calls back into its public methods
(`self.queues.…`). They import `controller.py` only under `TYPE_CHECKING` (for annotations), while
`helpers.py` avoids importing it at all — its play-action decorator types the controller through a
local `_PlayActionHost` Protocol — so there is no controller↔helper import cycle.

## Configuration

As a core module, the controller exposes config entries (returned through the standard core-config
mechanism, built in `config.py`). The per-queue entries (`get_queue_config_entries`, surfaced by the
Config Controller) repeat the headline settings with a *global* option, their default, that follows
the global value.

| Key | Scope | Default | Read by |
| --- | --- | --- | --- |
| `default_enqueue_option_<media type>` (artist, album, track, genre, playlist; hidden: collection, audiobook, podcast, podcast episode, sound effect, folder) | global | *auto* for a track (*play* while the queue plays or is paused, *replace* otherwise), *replace* for the others | `queue_loader.py`, for a play request that names no option |
| `default_enqueue_option_live_sources` | global | *replace* | `queue_loader.py`, for a radio station |
| `default_enqueue_select_artist` | global | `prefer_library` | `media_resolver.py` |
| `default_enqueue_order_artist` | global | `shuffled_tracks` | `media_resolver.py` |
| `default_enqueue_select_album` | global | `all_tracks` | `media_resolver.py` |
| `default_play_action_album_track`, `default_play_action_playlist_track` | global | `play_from_here` | clients only |
| `smart_shuffle_enabled` | global and per queue | off | `smart_shuffle.py` |
| `smart_shuffle_song_recency`, `smart_shuffle_artist_recency`, `smart_shuffle_duplicate_gap` | global | 1 week, 30 minutes, 3 hours | `smart_shuffle.py`, for Smart Shuffle, the managed pool and Autoplay |
| `autoplay_enabled` | global | on | `controller.py`, for a queue without a pinned override |
| `autoplay_mode` | global and per queue | `auto` | `autoplay.py` |
| `autoplay_playlist` | global and per queue | none | `autoplay.py`, from the level the mode comes from |
| `crossfade_enabled` | global | off | `controller.py`, for a queue without a pinned override |
| `crossfade_mode` | global and per queue | smart crossfade where it uses the analysis of the tracks, else standard | the Streams Controller |
| `smart_crossfade_style` | global and per queue | `automatic` | the Streams Controller |
| `crossfade_duration` | global | 8 seconds (3-15) | the Streams Controller, for a standard crossfade |
| `volume_normalization` | global and per queue | on | the Streams Controller |
| `pause_timeout` | global | 30 seconds (30-240) | `controller.py`, the pause watcher |

How artists and albums expand into tracks: an artist plays its top tracks, its library tracks,
its library tracks with the top tracks as fallback (`prefer_library`), or the tracks of its library
albums; an album plays all of its tracks or only its library tracks. Like the artist setting,
the album setting applies only to an album the user added to the library: any other album, such as
one stored when it was opened from an artist's discography, plays all of its tracks. An album in
the library none of whose tracks are in it fails with its own message. An artist plays its tracks,
or its library albums in random or release order. Top tracks are queued in the order the music
service ranks them, and only the queue's shuffle mixes them, as for a playlist. Tracks from the
library have no rank, so they are queued in random order. An album played on its own goes
through `_resolve_album`: one source, the album's loudness, and the play credited to the album.
Inside an artist, a genre or an Endless Mix its tracks come from the album's track listing
(`albums.tracks`, following the album selection), and each plays the best copy of that track.
The album orders leave out singles. They fall back to playing tracks for the top tracks selection
or an artist without library albums. An artist that is not in the library plays its top tracks.
Playing an artist never lists or expands the albums a provider has of it, as that costs a request
per release.

The play actions (what the play button on a track row inside an album or playlist starts: *play
from here* or *play track*) are **not read by the server at all**: they live here so every client
resolves the same behaviour from one discoverable, translated schema instead of each defining its
own local preferences. What clicking a media item does (open it or play it) is not a server setting:
each user picks it in the client, which keeps it in that user's preferences.

The on/off state of Autoplay and crossfade per queue is no config entry but a runtime command
(`player_queues/autoplay`, `player_queues/crossfade`) saved with the queue; a queue that pinned none
follows the global setting. A per-queue change of the crossfade mode or of volume normalization
restarts that queue's playback; a global change, and any change of the smart crossfade style, applies
from the next track.

Crossfade (switched per queue through `player_queues/crossfade`, with the global default as the
fallback) and the audio overlay (`player_queues/overlay`) follow the playback method of the protocol
the queue's player plays through (`get_playback_protocol`): crossfade needs a protocol that mixes
one item into the next with its method (`PlayerProtocol.mixes_item_boundaries`), the overlay a
continuous stream. For a sync group that is the protocol of its leader; a sync group without a
leader refuses nothing, as the member that leads it and the protocol it plays over are only picked
when it starts. A universal group always plays a continuous stream. Switching either on where that
does not hold is refused by `check_playback_method`, with an error that names the method to pick and
the player whose settings hold it (the leader, for a group); switching off always works. A provider
refuses its own features through it too, with texts of its own. A queue that has crossfade on where
it cannot play keeps the setting and plays without crossfade.

The queue's `crossfade_available` tells clients whether switching crossfade on would be accepted,
by the same rule. It is derived at runtime, not cached, and refreshed (with a queue update when it
changes) on every update of the queue's player and whenever a player config is saved, which covers
a changed playback method of a group's leader.
