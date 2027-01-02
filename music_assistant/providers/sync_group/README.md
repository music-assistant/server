# Sync Group Player Provider

## Overview

The Sync Group Player provider enables creating persistent groups of compatible speakers that play audio in perfect synchronization. Unlike temporary sync operations (manually syncing players together), sync groups are permanent player entities with their own queue and configuration.

### Key Features

- **Persistent Groups**: Created groups persist across restarts and appear as regular players
- **Protocol Compatibility**: Automatically enforces that only compatible players (same sync protocol) can be grouped
- **Dynamic Membership**: Optional support for adding/removing members during playback
- **Sync Leader Selection**: Automatically selects and manages the sync leader
- **Queue Ownership**: The sync group owns the playback queue, not individual members

## How It Differs from Manual Sync

| Manual Sync | Sync Group |
|-------------|------------|
| Temporary, dissolves when stopped | Permanent player entity |
| Queue belongs to leader player | Queue belongs to the group |
| Leader is explicitly chosen | Leader is auto-selected |
| Direct player-to-player sync | Abstracted group layer |

## Architecture

### Component Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                    SyncGroupProvider                             │
│  - Registers the stored sync groups with the players controller │
│  - Creates/removes sync groups via UI                           │
└─────────────────────────────────────────────────────────────────┘
                              │
              ┌───────────────┴───────────────┐
              │                               │
    ┌─────────▼─────────┐          ┌─────────▼─────────┐
    │  SyncGroupPlayer  │          │  SyncGroupPlayer  │
    │  "Living Room"    │          │  "Whole House"    │
    │                   │          │                   │
    │  sync_leader ─────┼──┐       │  sync_leader ─────┼──┐
    │  group_members:   │  │       │  group_members:   │  │
    │  - AirPlay A      │  │       │  - Sonos 1        │  │
    │  - AirPlay B      │  │       │  - Sonos 2        │  │
    │  - AirPlay C      │  │       │  - Sonos 3        │  │
    └───────────────────┘  │       └───────────────────┘  │
                           │                              │
              ┌────────────▼──────────┐      ┌────────────▼──────────┐
              │   Actual Player A     │      │   Actual Sonos 1      │
              │   (sync leader)       │      │   (sync leader)       │
              │   ┌──synced to it──┐  │      │   ┌──synced to it──┐  │
              │   │ Player B       │  │      │   │ Sonos 2        │  │
              │   │ Player C       │  │      │   │ Sonos 3        │  │
              │   └────────────────┘  │      │   └────────────────┘  │
              └───────────────────────┘      └───────────────────────┘
```

### File Structure

```
sync_group/
├── __init__.py      # Provider setup and config entries
├── provider.py      # SyncGroupProvider - creates/removes groups
├── player.py        # SyncGroupPlayer - group player implementation
├── constants.py     # Constants and feature definitions
├── manifest.json    # Provider manifest (builtin, non-disableable)
└── README.md        # This file
```

## Sync Leader Concept

The sync group doesn't directly play audio. Instead, it delegates to a **sync leader** - one of the member players that actually handles the playback and syncs the other members to itself.

### Sync Leader Selection

The sync leader is selected when the group is powered on (which forms the group). Selection is also re-evaluated when the current leader is removed from the group or becomes unavailable.

1. **Keep current leader**: If a leader exists and is still available, keep it
2. **Prefer session continuity**: When re-selecting after a leader change while playing, prefer a member that the live session already feeds, since only such a member can inherit the session without a teardown
3. **Prefer protocol continuity**: Otherwise prefer a member that supports the currently active output protocol, so the group at least stays on that protocol
4. **Prioritize static members**: For static groups, prefer members from the configured list
5. **First available**: Otherwise pick the first available member as leader

Within steps 2 to 5 the first member leads, unless it can group with none of the other members while a later member can: that member leads then. This only happens on what is certain. The first member gives way only while it is at rest: what it can group with is unknown while it follows another player, and can be narrowed by what it plays itself. A member that leads players of its own does not take its place. Members that can not group with the chosen leader are left out of the group.

In steps 2 to 5 a member that plays an input of its own, such as a soundbar its TV, does not lead while another member can: it is left to its input as any other member (see Starting Playback). When every member plays an input of its own, the first one leads and its input is stopped.

A group is formed after the first track of a play is chosen, so a group that is not formed can be asked for the channels its audio is pulled in (`pull_channel_count`). It answers for the member these steps select, on the protocol the players controller would group the members on (`get_next_group_protocols`), without grouping anything.

### Leader Responsibilities

The sync leader is the **source of truth** for the group's playback state:
- Receives the actual `play_media` command
- Syncs all other group members to itself
- Reports playback state, elapsed time, current media, and active source to the group (via the group's `_update_attributes` reading what the leader's protocols report)
- Contributes features (enqueue, gapless, volume, DSP) to the group

> **State derivation note:** The leader's own playback state does **not** mirror its parent group — that would create a circular dependency (group derives from leader → leader derives from group → both stuck at last value). Members of an active group report their own raw playback state; only manually-synced clients (`synced_to`) mirror their leader's state. The one exception is the fake pause of the group (see Pausing): a silent leader and its members show as paused while the group's flag is set, and a change of that flag updates them explicitly, as the group's own state follows the leader.

## Group Types

### Static Groups

- **Fixed membership**: Members defined at creation, cannot be changed during playback
- **Use case**: Permanent whole-home audio setup
- **Behavior**: All static members rejoin automatically when playback starts, except one that plays an input of its own (see Starting Playback)
- **All or nothing**: Taking a member out (playing on it, selecting a source on it, switching it off, ungrouping it) ends the session of the whole group. So does another sender that takes over the AirPlay receiver of a member
- **A failure does not end it**: The other members play on without a member that dropped out of playback. It still belongs to the group, which adds it again once it is back, unless it plays something of its own by then. While the leader plays an input of its own, such as a soundbar its TV input, the group adds no member back. Neither does it add back a member that left the group by itself, such as one its leader let go outside Music Assistant (see A Member That Leaves Outside Music Assistant) or a Sendspin speaker that sent `client/leave` or reported itself unavailable (`left_group_by_itself`): it is back once the group forms again
- **Neither does an announcement on a member**: An announcement played as media on a member that follows the leader takes it off the leader for the clip (`lets_out_for_announcement`). The other members play on, and the member is added back to the leader afterwards, also when the clip failed. It still belongs to the group meanwhile, as a member that dropped out. An announcement on the leader still stops the group for the clip

### Dynamic Groups

- **Flexible membership**: Members can be added/removed at any time
- **Use case**: Ad-hoc grouping based on current needs
- **Behavior**: Supports `SET_MEMBERS` feature for runtime changes
- **A failure takes no member away**: The group plays on without a member that dropped off the network. It still belongs to the group, which adds it again once it is back, as a static group does. One that plays something of its own by then is added once that ended, and one that is switched off once it is on, as the group does not switch it on for this. When the leader drops off, another member takes over and keeps the lead. When all members drop off the group stops, and has them all again once they are back. The same member leads then, as its device may still hold the others. A group that Fake power control keeps on while it plays nothing holds on to its members the same way. While the group has no leader it lists a member that is away, and one the user takes out then stays out. While it has a leader the member is not listed, so it can only be taken out once it is back
- **Configuration**: Enable "Dynamic members" option when creating the group

## Protocol Compatibility

Players can only be grouped if they support the same sync protocol. This is enforced through the `can_group_with` mechanism. When a group is created:

1. **First member added**: The first member that lists players to group with becomes the reference
2. **Subsequent members**: Are added when the reference and the member can group, which is when either of the two lists the other. `can_group_with` holds what a player can take as a member right now: it leaves out a player that leads a playing group, and a player that follows another one lists nothing, so its sync leader's list stands in for it
3. **Incompatible players**: Silently skipped

A group goes by what a member can group with once the group plays on it: its `can_group_with`, plus what its audio protocols can group with. A source of its own, such as a TV input, keeps the latter out of its `can_group_with`, and the queue of the group replaces that source. The sync leader of a formed group counts with its `can_group_with` alone, as the group hands new members to it: a group that plays the TV input of its leader takes no member that only the audio protocols of the leader can group with.

- **Empty group**: Offers every player that can group, including one that follows another player
- **Group with members**: Offers its members and every player one of them can group with. It passes over a member that is offline or follows another player, which lists nothing; with no member left, it offers as an empty group
- **Forming**: Drops the members the sync leader can not group with, unless it lists none

### Compatible Protocol Examples

- AirPlay players can group with other AirPlay players
- Sonos players can group with other Sonos players
- Squeezelite players can group with other Squeezelite players, through their Sendspin outputs
- **Cross-protocol grouping is NOT supported**

## Protocol Linking Integration

The sync group leverages the Player Controller's protocol linking system through its elected sync leader. This is important for devices that support multiple streaming protocols.

### How It Works

When a sync group starts playback:

1. **Sync leader is elected** from the group members
2. **Play command forwarded** to the sync leader via `_handle_play_media()`
3. **Protocol selection happens** on the sync leader using `_select_best_output_protocol()`
4. **Best protocol chosen** based on:
   - Protocol already grouped/synced with other players (highest priority)
   - User's preferred output protocol setting
   - Native playback if available
   - Best available protocol by priority

### Example Scenario

Consider a sync group mixing a player with several protocols (a Denon AVR) and AirPlay devices:

```
┌─────────────────────────────────────────────────────────────────┐
│                    Sync Group: "Living Room"                     │
│                                                                  │
│  Members: Denon AVR, HomePod, Apple TV                          │
│  Sync Leader: Denon AVR                                          │
│  Compatible via: AirPlay protocol                                │
└─────────────────────────────────────────────────────────────────┘
                              │
                              │ play_media() forwarded to leader
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│              Denon AVR (Sync Leader)                             │
│                                                                  │
│  Linked Output Protocols:                                        │
│  - AirPlay  ◄── selected (members are AirPlay-compatible)        │
│  - Chromecast                                                    │
│  - DLNA                                                          │
│                                                                  │
│  → _select_best_output_protocol() chooses AirPlay                │
│  → Syncs HomePod and Apple TV via AirPlay protocol               │
└─────────────────────────────────────────────────────────────────┘
```

In this scenario, the Denon AVR has three output protocols available. Since the other sync group members (HomePod, Apple TV) are AirPlay devices, the protocol selection logic picks AirPlay as the output protocol. All three devices then sync together via AirPlay.

### Why This Matters

- **Unified experience**: Users interact with one sync group player
- **Automatic optimization**: The leader picks the best protocol for its device type
- **Protocol-aware syncing**: Members sync using their native protocol (Sonos-to-Sonos, AirPlay-to-AirPlay)
- **Fallback support**: If the native protocol is unavailable, the other output protocols of a player provide alternatives

For detailed information on protocol linking, output protocol selection, and how devices with multiple protocols are handled, see the [Player Controller README](../../controllers/players/README.md#player-playerprotocol-and-playerstate).

## Group Lifecycle

The group's lifecycle is driven by **power**:

- `power(True)` **forms** the group: selects a sync leader and syncs all members to it
- `power(False)` **dissolves** the group: ungroups all members from the leader and clears the sync leader
- `stop()` stops the leader and dissolves the group, unless Fake power control keeps the group powered
- `hold()` silences the leader while what the group plays is paused, and keeps the group formed

This mirrors how a typical AVR or stereo system behaves: turn it on, it's an active output; turn it off, it's gone.

### Powering On

```
1. cmd_power(syncgroup, True)  (also called implicitly by play_media / play)
   │
2. _form_syncgroup() runs
   │
   ├─► Ensure static members are included in _attr_group_members
   ├─► Select sync leader (if not already set)
   ├─► Move sync leader to the front of the member list
   ├─► If leader is currently playing something else, stop it (and wait for IDLE)
   └─► cmd_set_members on the leader to sync the remaining members
   │
3. _attr_powered = True ; state event emitted
```

### Starting Playback

```
1. User starts playback on SyncGroupPlayer
   │
2. play_media(media)
   │
   ├─► Optimistically set _attr_current_media / _attr_active_source
   ├─► _form_syncgroup()            # idempotent - recovers if dissolved-but-powered
   └─► _handle_play_media(sync_leader, media)   # leader actually plays
   │
3. Leader starts playback, synced members follow
```

A member that plays an input of its own, such as a soundbar its TV, is left to it when the
group forms. A dynamic group drops it as a member, as one that left by itself (see A Member That
Leaves Outside Music Assistant). A static group leaves it out until the group forms again, also
once it stopped playing that input.

A group that forms with the leader of another group's session as a member (or as its own
leader) takes those players from the other group. A dynamic group that still has players online
removes the taken ones and plays on with a new leader, as when a user removes them. Any other
group goes idle, and stopping it leaves this group be.

### Selecting an Input

The inputs of the group are those of its sync leader. A group that is not formed lists the ones
of the member that would lead it (see Sync Leader Selection), and selecting one forms the group
before that member switches to it. That member leads even when a member before it is powered on
for the selection and could lead too, so the input that plays is the one that was offered. If the
leader does not report playing on the input, the group dissolves after the idle grace.

### Pausing a Live Source

```
1. A live source (such as Spotify Connect) pauses on the SyncGroupPlayer
   │
2. The player controller shows the group as paused (fake pause) and calls hold()
   │
3. hold() silences the leader's output; the group stays formed
   │
4. The leader and the members show the fake pause of the group
   │
5. play_media plays on with the same members; a stop or the pause timeout stops the group as any stop
```

The group's queue pauses the same way when its leader has no pause of its own, or one that would
stop it: the group reports `stops_on_pause` from the protocol of its session. That includes a leader
that can pause, but not on that protocol, such as an AirPlay speaker that leads a Sendspin session.

### Stopping Playback

```
1. User stops playback on SyncGroupPlayer
   │
2. stop() forwarded to sync leader
   │
3. The group dissolves, unless Fake power control keeps it powered
```

### Powering Off

```
1. cmd_power(syncgroup, False)
   │
2. If currently playing/paused: stop() first
   │
3. _dissolve_syncgroup()
   │
   ├─► cmd_set_members on leader to remove all sync children (waits up to 5 s until the
   │   leader reports that it let go of them)
   ├─► Clear leader's active_output_protocol (when leader is not still playing)
   └─► sync_leader = None
   │
4. _attr_powered = False ; state event emitted
```

### State Polling

While the group is playing, `SyncGroupPlayer.poll()` is called every 1 second to refresh `elapsed_time` from the sync leader. When idle, the poll interval drops to 30 seconds. This avoids the per-second eventbus cascade that would happen if we forwarded every elapsed_time tick from the leader through the group's update chain.

## Dynamic Member Management

When `SET_MEMBERS` is called on a dynamic group:

### Adding Members

1. Validate the member exists, is available, and is not in the members filter
2. While the group is not formed, the member that would lead it stands in for the sync leader, for an empty group one of the new members; without one the member is just registered. Sync happens when the group is next formed
3. Otherwise check compatibility with what the current sync leader can group with (see Protocol Compatibility), which covers what every output protocol of the leader can group with, so e.g. an AirPlay-only player IS valid for a Sonos leader that also has an AirPlay protocol
4. Incompatible members are **not** registered (avoids stranding orphan entries in the group)
5. Compatible members are appended to the internal member list and forwarded to `cmd_set_members` on the leader, which handles protocol selection (and possibly switching the leader to a different output protocol so the new member can be grouped via that protocol)

### A Player That Joins Outside Music Assistant

A player can join the sync leader outside Music Assistant: a Sonos speaker that is added to the playing group in the Sonos app. The group lists it at once, as its `group_members` are those of its leader.

1. A dynamic group takes the player as a member once its leader reports to hold it, unless the allow-list leaves it out. From then on it is a member as any other: a change of leader can hand the session over to it, and the group includes it the next time it forms
2. A static group does not take a player that is none of its configured members. It plays along for as long as the leader holds it

### A Member That Leaves Outside Music Assistant

A member can leave the sync leader outside Music Assistant: a Sonos speaker that is taken out of the group in the Sonos app or switches to its TV input, a Sendspin speaker that sends `client/leave`, a Cast device that another app takes over.

1. A dynamic group drops the member once its leader has not held it for the debounce. It stays out as a member taken out in Music Assistant does: the next playback and a change of leader leave it out
2. A loss the leader reports while a command works on the group (forming, dissolving, a hand-over) is the group's own doing and does not count. Neither does a member whose protocol brings itself back to the group (`rejoins_group`, an AirPlay speaker that lost its stream or a Squeezelite player that connected again), nor one that dropped off the network, also when only the protocol it played over did: it stays until it is back. A member that itself still reports to follow the leader is judged later: a Sonos leader lets go of a speaker that restarted before its lost connection is noticed
3. A static group keeps it as a member, but leaves it out of its playback until the group forms again, as at a play after a stop. Neither the re-add of members that dropped out nor a change of leader takes it back, and neither does a next item the group plays meanwhile, also not one its queue starts while the group waits idle for a moment

### Removing Members

1. Remove from the internal member list (static members cannot be removed). A member that dropped off the network while the group plays or is on stays in it, and is only released by the leader (see Dynamic Groups)
2. If removing the **sync leader** while playing:
   - If the protocol that carries the session can hand it over (`can_hand_over_session` on the protocol — currently AirPlay, Snapcast and Sendspin, and Sonos while the leader plays an item that is served to it in parts, as a file or an HLS stream with its length), perform a **seamless handoff** at the protocol level: pick a new leader from the live session, then call `set_members(player_ids_to_remove=[old_session_protocol_id])` on the protocol that carries the session and `set_members(player_ids_to_add=[remaining_protocol_ids])` on the new leader's protocol of the same domain. Remaining members keep playing.
     A provider may hand its session to another member than the one picked: Sonos chooses the member that coordinates the group itself. Once the old leader stepped out, the group follows the member whose protocol of the session lists the picked member in its group, and the second call goes to that member. Until then the group keeps reporting what it played: the member that was picked does not report for the session, and it gets the output back that it had.
     The protocol of the session becomes the active output of the new leader, as a play on it would have made it: a member that followed its leader on its own protocol has none, and a pause of the group would stop it instead.
     Other members removed in the same command are released by the old leader first, as the handoff only takes the leader itself out of the session.
     Members the old leader holds outside that session (e.g. a Sonos speaker that follows it natively) are released before its stream ends. Those that can be reached on the session's protocol join it once the new leader has taken over, the others leave the group. A released member that has the session's protocol, but can not play on it yet, gets a few seconds to come back on it (a LinkPlay speaker advertises its AirPlay receiver again only once its native leader let it go). That wait runs after the old leader's lock is let go of.
   - If no remaining member is part of the live session (e.g. only freshly-added players are left), or the protocol doesn't support handoff: fall back to **dissolve + re-form** (brief audio gap)
3. If removing a non-leader member: forward to `cmd_set_members` on the leader

### Losing the Sync Leader

A leader whose stream died, or whose AirPlay receiver left the network, is not removed from the group: its provider reports the loss through `on_session_leader_lost`, for static and dynamic groups alike.

1. While the group plays and the protocol can hand the session over, the session is handed over with the same seamless handoff as above, to the members it still feeds once the lost leader is out of it
2. The lost leader stays in the internal member list, so it is part of the group again once it re-joins and the next time the group forms. It is last in line to lead a dynamic group; a static group goes by its configured order
3. Without a member that is still fed, the group is left to the caller, which ends the session

A leader whose receiver another sender took over is ungrouped instead, as if the user took it out: a dynamic group plays on without it, a static group ends.

### A Leader That Leaves by Itself

A leader can leave the live session outside Music Assistant while the session plays on, held by a player that followed it: a Sonos speaker that is taken out of its group in the Sonos app. Its provider reports this through `on_session_moved` and names the player that holds the session. Sonos does so while the group plays an item that is served to the leader in parts, as a file or an HLS stream with its length; a group in any other state is stopped, and so is a group that does not follow that player.

1. The group follows that player: it becomes the sync leader and takes over the members that remain. The leader that left is not asked to step out, and it reports for itself again only once the group follows the player
2. A dynamic group drops the leader that left. It follows any player it allows as a member, and takes one that joined its leader outside Music Assistant as a member
3. A static group only follows one of its configured members. It keeps the leader that left as a member and plays on without it, as without any member that left by itself: it is back once the group forms again (see A Member That Leaves Outside Music Assistant)

### Removing Last Member

If the last member is removed, the group is dissolved (leader stopped, sync_leader cleared) and its
queue stops, as at a stop of the group. The queue also stops when a removed leader leaves no member
that can lead, and when the debounced re-form gives up: its members left meanwhile, none of them can
lead, or they still follow another player.

## Feature Inheritance

The SyncGroupPlayer has limited base features but inherits additional capabilities from the sync leader and the members:

### Base Features
- `PLAY_MEDIA` - Always supported
- `POWER` - Only when the user assigns the Fake power control (the group forms on play and dissolves on stop, so an explicit power toggle is opt-in)

### Features from Sync Leader (when active)
- `ACCURATE_TIME` - Playback position accurate enough for word-by-word lyrics
- `ENQUEUE` - Queue next track
- `GAPLESS_PLAYBACK` - Seamless track transitions
- `MULTI_DEVICE_DSP` - DSP processing

`ACCURATE_TIME` is a capability the group reports only while its active sync leader does, never
when the group is dormant. The remaining features are capabilities of the sync leader, and the
commands behind them are only ever forwarded to it, so a member cannot add them.

### Features from Members
- `VOLUME_SET` - Volume control
- `VOLUME_MUTE` - Mute control

Volume and mute are fanned out to every capable member of the live session, so they are advertised when the leader **or** any available session member supports them. While dormant (no sync leader) all of the features above are derived from the available configured members instead.

### Dynamic Feature
- `SET_MEMBERS` - Only if group is configured as dynamic

## Configuration Options

### Group Members

Multi-select list of players to include in the group. Only non-group players are shown as options. For static groups, these are the permanent members. For dynamic groups, these are the initial members.

### Enable Dynamic Members

Boolean option to allow runtime member changes. When enabled:
- Group supports `SET_MEMBERS` feature
- Members can be added/removed via UI or API
- Group can start with zero members

## Provider Details

### Ids and Settings

A sync group is a `PlayerProtocol` with the virtual role: the players controller builds the group's `Player` from it.

- The protocol id has the format `syncgroup_{random_8_chars}` (e.g. `syncgroup_ab12cd34`); a new group gets a player with an id of its own, minted by the controller (`pl…`). Only a group whose player keeps an id it already has in the stored config can have equal ids.
- The group names its members by **player id**: the configured members, the allow-list, `group_members` and `static_group_members`. The member lists and the dynamic toggle are settings of the group protocol and live on its record (`player_protocols/{protocol_id}`); the power control is a setting of the player (`players/{player_id}`).
- The protocols of the members speak protocol ids of their own provider. The group only uses those for the seamless leader handoff, where it talks to the member protocols directly, and translates what they report back to player ids.

### Provider Features

- `CREATE_GROUP_PLAYER` - Create new sync groups
- `REMOVE_GROUP_PLAYER` - Delete sync groups

### Builtin Provider

The Sync Group provider is:
- **Builtin**: Automatically available, no installation needed
- **Single instance**: Only one provider instance exists
- **Non-disableable**: Cannot be disabled by users

## State Properties

The SyncGroupPlayer reads most state from the sync leader: what its protocols report where the leader's final values would route back to the group (see the leader-responsibilities note above), else the leader's final values:

| Property | Source |
|----------|--------|
| `powered` | `_attr_powered` — set by `power()`, the canonical "is this group active" signal |
| `playback_state` | Sync leader's `playback_state` (or IDLE if no leader) |
| `elapsed_time` | Sync leader's `elapsed_time` |
| `elapsed_time_last_updated` | Sync leader's `elapsed_time_last_updated` |
| `current_media` | Reported by the protocol that carries the session (set optimistically in `play_media`) |
| `active_source` | Reported by the protocol of the leader's device (set optimistically in `play_media`) |
| `source_list` | Listed by the protocol of the leader's device, or of the member that would lead while dormant |
| `group_members` | Sync leader's `group_members` (preferred) or internal list |
| `can_group_with` | Aggregated from what all current members can group with (see Protocol Compatibility) |
| `supported_features` | Base features + features inherited from the active sync leader |

An input that the leader plays itself, such as the Optical In of a WiiM, takes precedence over the queue the group remembers (`trusts_reported_source`), so the group returns to it after an announcement. That needs a leader whose device trusts its own reported source, and it leaves out:

- An input the speaker can only report (`passive`), as nothing can select it again
- An input with play/pause (`can_play_pause`), as a resume sends it a play instead of selecting it, which plays the announcement again
- Any input while the leader plays over another output protocol, as the report of the device can be stale then

The names in the shared `EXTERNAL_SOURCES` list, such as `line_in`, take precedence in all of these cases.

## Related Documentation

- [Player Controller README](../../controllers/players/README.md) - For understanding player management, protocol linking, and sync coordination
