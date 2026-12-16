# Creative Tonie

Puts tracks of the user's own music files on the official Creative Tonies (Toniebox) of a
mytonies account, through the Tonie Cloud (not TeddyCloud). The app shows them in the
"Creative Tonies" view (`/creative-tonies`): the library on the left, the chapters of the
selected tonie on the right.

## Own files only

Only tracks with a mapping on `FILESYSTEM_PROVIDER_DOMAINS` are added and exported: the same
rule audio analysis follows. Audio of a streaming service is never written to disk or uploaded
(see the Usage Policy). `add_to_draft` leaves other tracks out and reports how many it skipped;
an item without any own-file track is refused with `no_own_files`. Of those, it only takes
mappings on the music sources the calling user may use (`playback_sources_for`), so nobody puts a
track of another user's private source on a tonie. The draft remembers who added each new track,
and the save exports it from that user's sources. `creative_tonie/tonies` also returns these
sources (`sources`), so the library of the view lists only what can be added.

## Drafts

Every tonie has a draft in memory: the chapters it should have. Adding, removing, renaming and
reordering only change the draft. An entry is either a chapter already on the tonie (`"c"` +
chapter id) or a track to upload (`"n"` + random hex, with its uri). A clean draft follows the
cloud; a changed (dirty) one keeps its order and only takes the duration and transcoding state
of its chapters, drops chapters deleted elsewhere and appends chapters added elsewhere (the
mytonies app). Every change of its entries (order, titles, chapters added or deleted) raises
its version; an update based on an older version is refused, so two open views can not
overwrite each other. The duration and transcoding state of a chapter do not change the
version, so a chapter the cloud finishes converting refuses no edit.

Drafts are not stored: a restart discards unsaved changes.

## Saving

Saves run one at a time in a worker task:

1. export each new track as MP3 (192 kbit/s) through the stream pipeline and upload it to the
   Tonie Cloud; the tonie does not change yet
2. set the kept chapters (removals, titles, order), which frees the space
3. append the new chapters, one at a time, each followed by a reload that finds the chapter it
   became: the new chapter id with the uploaded file
4. put everything in the order of the draft

Setting the chapters replaces all of them. So the draft remembers the chapter ids of the cloud
it has seen, and a save stops (before the upload and again before step 2) when the tonie has a
chapter the draft has not seen or lost one it keeps. The draft stays as it is; the next reload
takes in the change and the user saves again.

A save works on a copy of the draft. While it is queued or running, the draft can not be
changed or discarded (`saving`); only tracks can be added, and they stay in the draft
afterwards. After a save the draft is rebuilt from the chapters as saved, so it holds no track
twice and keeps every chapter even when the reload of the tonies fails. When a save stops after
some tracks were appended, those tracks become chapters of the draft, so saving again does not
upload them twice; a track whose reload failed right after its append is found by its uploaded
file in the reload after the save. A chapter that turns up elsewhere while appending stops the
save as well. When the plugin unloads during a save, the save is cancelled and nothing runs
after it.

After a save the cloud converts the new chapters for a while and reports them, and the tonie,
as empty. Until it knows their length, the plugin counts them with the length they were
uploaded with, keeps the largest capacity it has seen, and reloads the tonies every 15 seconds
until nothing is converting any more. A reload that overlaps a change of a save is not taken
in, so it can not bring back the tonie as it was before.

## Tempo

A draft has a tempo (1.0 to `MAX_TEMPO`, 1.15): its new tracks are exported that much faster
with ffmpeg's `atempo` filter, which keeps the pitch, so a little more fits on a tonie. Chapters
already on the tonie keep their length; the cloud does not hand their audio back. The capacity
check counts the new tracks at the tempo of the draft.

## Commands and events

All commands need `library.write`: `creative_tonie/tonies`, `creative_tonie/draft`,
`creative_tonie/draft/update`, `creative_tonie/draft/add`, `creative_tonie/draft/discard` and
`creative_tonie/save`. Every change of a draft or a save is announced as `PROVIDER_EVENT`
`{"event": "updated", "tonie": <key>}` with the instance id `creative_tonie`; the app refetches
on it.

## Tonie Cloud

`tonie_cloud.py` is a small client for the unofficial interface the mytonies app uses
(`api.tonie.cloud/v2`, login at `login.tonies.com`).
