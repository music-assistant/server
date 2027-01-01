# Spotify provider

Music provider for Spotify: catalog/library access through the Spotify Web API, and
audio playback through one of two **playback backends** (chosen explicitly in the setup
flow, stored per instance):

- **`backends/librespot.py`** — the bundled community librespot fork. One
  `librespot --single-track` process per item, yielding the original Ogg Vorbis stream
  (passthrough). Simple, but relies on reverse-engineered internals that Spotify is
  phasing out: only accounts that used such an engine in the past year can still play on it.
  When Spotify refuses the audio key of three different items in a row, with none playing in
  between, the provider unloads with an error asking the user to reconfigure and choose Soloist.
- **`backends/soloist.py`** — Spotify Soloist, Spotify's official headless client. One
  `soloist --single-track` run per item, rendering into a private PulseAudio capture
  sink (`music_assistant/helpers/pulse_capture.py`) whose FIFO is read back slightly
  above realtime pace as s32le/44.1kHz PCM. Driven over the daemon's local WebSocket API.

Source capacity is **3** on librespot (two playing queues plus a prebuffer) and **1**
on Soloist: the account's single stream. The queue's prefetch takes the freed slot the
moment an item has fully arrived.

The provider itself (`provider.py`) stays backend-agnostic: it owns the Web API,
parsing, StreamDetails and the audiobook chapter logic, and hands canonical
`spotify:<type>:<id>` URIs to the backend behind the `SpotifyPlaybackBackend` contract
(`backends/base.py`).

## Library listings

The library sync reads the saved tracks, albums, shows and audiobooks 50 per request, and keeps
the pages in the page cache under the ETag of a one-item request for the start of the listing,
which changes with the newest item and the item count. An unchanged listing is served from the
cache after that one request. The Liked Songs playlist reads the same `me/tracks` pages.

Spotify lists the saved tracks, albums and shows newest first. Next to their pages, the provider
keeps a small state row per listing: the ETag the pages belong to, the item count, the first
entry and the time all pages were last requested from Spotify. After a change it requests the
first page and stores the new state. The other pages are rebuilt from the held ones under the new
ETag, so the change costs two requests, only when:

- all pages were requested less than a week ago, as entries beyond the first page are not read
  again otherwise;
- the held pages have their full length and the count of the held state, and the held first page
  starts with its first entry;
- the first page has its full length and the item count of the change check, and shows only new
  entries above the start of the held listing, an entry being an item together with the date it
  was saved, and the item count grew by exactly that many.

Any other change requests every page that is not rebuilt. A rebuild keeps the time of the last
full read, so all pages are requested again at the first change a week after it, and the rebuilt
pages expire a week after it, so the next sync that runs requests them again, changed or not,
which counts as a full read. Saved audiobooks carry no save date, so their listing is read whole
after every change.

A scheduled library sync is skipped when the listing's sync marker equals the one of the last
complete sync (`get_library_sync_marker`). A sync a user starts and one scheduled sync a week
always run in full, which catches what the marker cannot see. For saved tracks, albums and
audiobooks the marker is the item count and the ETag of the one-item change check, which a sync
right after it takes from the short cache, so the marker costs no request of its own. A skipped
sync reads nothing: expired pages are requested by the next sync that runs. For audiobooks, which
carry no save date, that ETag covers only the first one, as it does for the page cache. A listing
without an ETag or a count gives no marker. Saved shows and playlists have none, as a new episode
or a playlist edit leaves their listing unchanged, and neither do the followed artists, as the
start of that listing shows only part of them, in an order Spotify does not document.

A sync in which items failed stores its marker only when the same items failed in the sync
before it: an item that failed once is tried again by the next sync, while one that keeps
failing does not make every sync run in full.

The saved tracks are the account's likes (`library_tracks_are_likes`). On an account of one
person (with an owner, or in a home with a single person, not counting service users such as the
Home Assistant system user) the library sync reports every saved track as that person's like,
and a track that was not in the previous listing was liked in Spotify since the last sync, so
that like replaces a like removed in Music Assistant or a dislike. With sync back on, a like on a
track in Music Assistant saves it, and a removed like or a dislike removes it from the saved
tracks. An account several people share holds none of their likes, so its saved tracks and their
likes stay apart. The marker of the saved tracks carries a suffix for the likes and the account's
owner, as they are part of what a track sync imports.

## Podcast episode lists

Spotify lists a show's episodes newest first, 50 per request, so loading the whole list of a
long-running show takes dozens of requests. The provider keeps each podcast's episode list,
with the episode count Spotify reported, and brings it up to date from the first page of the
listing:

- New episodes are the ones on the first page above the first episode already held. When the
  count Spotify reports equals the held count plus the new episodes, the updated list is taken
  as complete, and the update took one request.
- When it is lower, the provider takes the difference off the oldest end and checks that the
  last page of the listing ends the same way. That covers a feed that keeps a fixed number of
  episodes and drops its oldest for each new one, in two requests.
- Anything else (no held list, more than a page of new episodes, an episode removed from the
  middle, or a first page that does not continue with the start of the held list) loads the
  whole listing again.

The list is served without a check for 12 hours, so the background jobs check it at most about
twice a day. A refresh, and a sync that sees the episode count change, check it right away.
Played state and resume points in the list only come from the pages read.
Playing a podcast skips the episodes the list marks as played and, with podcast progress sync
on, requests the live resume point of each one it does not, until it finds the one to play. So
when a person (not a background job) asks for the list and its oldest unplayed episode lies past
the first page, the provider also reads the page that ends with that episode, at most once an
hour and not after a whole load, which keeps that walk short for episodes finished in the
Spotify app. Entries Spotify cannot resolve are left out of the list but count in the listing,
so that page starts as many places further down. The played state of episodes on neither page
stays as it was until the list is loaded whole again, and so does a removal hidden by an
episode added further down the listing, which leaves the count unchanged.

## Soloist specifics

The heavy lifting (managed binary install with 90-day build expiry, WebSocket client,
audio prefs, wire models) is shared infrastructure owned by the Spotify Connect provider
(`providers/spotify_connect/soloist/`) — do not duplicate it here.

- **Setup**: Soloist step (download consent, with the backend choice on the same step) →
  personal API key (created with a Premium account) → `soloist --pair` against a
  flow-private data dir, which the provider adopts into
  `<storage>/spotify/<instance_id>/soloist-data` on the next load.
  A fresh setup preselects Soloist; existing configs without a backend value keep using
  librespot, and a reconfigure preselects that for them. For a new setup and a setup on
  Soloist the choice is an advanced setting, so librespot is only offered openly to a setup
  that is on it or to a system Soloist cannot run on. When another Soloist setup on the
  server has a key to take over (`find_reusable_api_key`), the consent is prefilled and
  the key step is skipped.
- **The pairing has to be the same account as the sign-in**, or the library and the audio
  come from different places. The engine records the paired account as its per-user state
  directory (`settings/Users/<username>-user`, the canonical username, i.e. the signed-in
  id lowercased), which is the only place that identity is written down. Checked after
  pairing and before keeping an existing pairing on reconfigure; a session whose account
  cannot be read never blocks setup, mirroring the librespot credential check.
- **A lost pairing is caught from the engine's own report.** The daemon narrates its
  startup on stdout — `restoring session`, then `logged in as <username>` — and with
  nothing to restore it advertises itself for pairing instead (`waiting for login -
  connect to "<name>" from your Spotify app`) and sits there. That line fails the item and
  raises `LoginFailed(soloist_pairing_required)`, which takes the provider out of service
  and sends the user back through setup — but only once it is confirmed against the stored
  session: a daemon still restoring one can announce itself the same way, and acting on
  the line alone would fail playback on a perfectly good pairing.
- **A login Spotify refuses for good is caught on the next run.** The engine keeps its
  login in its cache (`cache/dbrts`), not in the per-user directory above, and erases it
  when Spotify refuses it (measured with a refused API key). The run that met the refusal
  prints `login failed` and fails only its item (below). Every later run prints
  `--single-track requires stored credentials` and exits at once, and that line raises
  `LoginFailed(soloist_pairing_required)` like a lost pairing, without the check against
  the stored session: the engine has nothing left to log in with. The per-user directory
  the engine left behind is removed then, so setup pairs again instead of offering to keep
  a pairing that is gone. `auth_state` cannot carry that decision on its own:
  `logged_in=false` is also what a healthy daemon reports before it finishes restoring,
  and nothing tells it apart from a daemon that simply cannot reach Spotify. A sign-in
  that never arrives prints neither line, so the queue
  fails the item with a plain `Timeout waiting for audio data`, next to the run's own
  warning of how far it got (below): the queue's readiness budget (`BUFFER_READY_TIMEOUT`,
  plus any capacity wait) starts before the session's own `_STARTUP_TIMEOUT_S` and runs
  out first, cancelling the producer where it waits. Either budget running out fails only
  the item: a sign-in that never arrived is never read as a lost pairing. The daemon's own
  output is logged at DEBUG behind the `[soloist]` prefix.
- **A run that ends without audio says how far it got.** Whatever cut it short, the
  queue's budget included, a run that failed before its first audio, or waited for it
  longer than `_SLOW_START_S`, logs one warning: no response from the engine, exited
  (with its exit code), did not sign in, signed in but did not start the track, or
  started it without delivering audio (with the engine's last status), plus the known
  engine lines that appeared and the Soloist build. A run stopped sooner without an error
  is a skip, and stays quiet. The diagnostics keep the last `_DIAGNOSTICS_RUNS` runs the
  same way (outcome, seconds from the spawn to each stage, exit code, engine status, known
  engine lines, the run's own error), without engine output or uris. An engine that exits
  during the start ends the wait at once and fails with its most specific error: the data
  directory still busy, an expired build (exit code 10, replaced on the spot), or the exit
  code.
- **A sign-in Spotify turns down is a failed item, not a lost pairing.** The daemon then
  prints `login failed: make sure --api-key is valid`, keeps running and reports nothing
  else: no event, no exit. Seen in production as a one-off that the next daemon, with the
  same key and session, did not repeat. The line fails the item at once with a plain
  `AudioError` (the queue moves on, the item stays available) instead of leaving a daemon
  that will not play to sit out the startup budget. A key that really is bad fails every
  track the same way, so the message says to check it; the queue stops after its load
  attempts run out and shows that message.
- **Streaming quality** is a provider option, shared with the Spotify Connect provider's
  tiers and defaulting to lossless. It is a ceiling: Spotify serves the best the account
  is entitled to below it. Hidden on librespot, which passes Spotify's own file through.
- **Two formats per stream.** The engine decodes internally and never reports what it
  fetched, so `audio_format` states the configured ceiling — FLAC 24-bit/44.1kHz for
  music on the lossless tier, otherwise Ogg Vorbis at that tier's bitrate — which is
  what the Spotify apps show too, and only music is ever lossless. What actually arrives
  is the capture sink's PCM, declared as `decoded_audio_format`; that is the format the
  streams core hands ffmpeg, while `audio_format` is for display. Note MA classifies
  24-bit/44.1kHz as hi-res rather than lossless.
- **Catalogue format.** Tracks and albums are listed (`catalog_audio_format`, on their
  provider mappings) as FLAC 16-bit/44.1kHz only on soloist at the lossless tier, and as
  Ogg 320 otherwise; audiobooks and episodes keep their Ogg format. It is CD quality
  rather than the stream's 24-bit claim because the real bit depth is never reported, and
  source selection would otherwise rank every Spotify track above a local lossless copy.
  A one-time library migration stores it on the mappings of existing library items.
- **One daemon per data directory**: the engine refuses to start while another
  run still holds it, so `_run_lock` covers the teardown as well as the
  bookkeeping — a replacement run is never spawned before the previous daemon
  has been reaped.
- **One engine run per item**: a run is one `--single-track` daemon. It plays its one
  URI with shuffle and repeat off, reports `idle` when the item ends and exits. The
  next item, a skip and a jump each get a fresh run, which costs a spawn and a sign-in:
  about 0.7 s from the spawn to the first audio. Nothing is queued on the engine, so the
  account's crossfade setting and its own Spotify queue have nothing to act on.
- **A seek keeps the engine**: a stream that lets go of its run before the item ended
  (a seek, a restart, a skip, a stop) leaves the daemon running for 2 s
  (`_SEEK_GRACE_S`), its audio read and dropped. A new request for the same item within
  that time seeks the running engine over the WebSocket: sink suspended, FIFO drained,
  seek confirmed by a position report, sink resumed. Any other request, or none, stops
  the daemon, and an engine that owed audio for 5 s (`_STUCK_ENGINE_S`) is not kept at
  all. A request that finds the engine gone (a resume after a pause, a seek the engine
  would not take, a normalization switch that changed) gets a fresh run, which seeks the
  same way before any audio is released.
- **An episode plays from where it was asked to**: Spotify keeps a resume point for podcast
  episodes and audiobook chapters, and the engine starts them there by itself. A run asked
  for the start of one waits for the engine's first `playing` report, with the audio held in
  the cushion. At the start of the item that audio is kept, so nothing is lost and no seek
  is needed; further in, or with no report within 5 s (`_START_POSITION_TIMEOUT_S`), it is
  dropped and the engine is sought to 0. A `buffering` report does not count: the engine can
  report 0 while it loads and then play from further in. That also makes it look as if it took
  a seek it dropped, so a run that had no report yet checks once more after the seek. Tracks
  have no resume point and skip all this.
- **One stream slot**: a Spotify account supports a single active stream, and the run
  is it. A request for another item while a stream holds the run is reported as
  `ProviderStreamLimitError` capacity: a speculative prepare gives up softly (or waits
  its slot budget out), and the real request gets the slot once the stream holding it
  is released. A start on *another player* while a run plays is refused at once with
  `ProviderStreamHeldError`, naming the player that holds Spotify: the run delivers at
  playback pace, so nothing would free the slot within the wait budget anyway. With the
  account's take-over setting on, a start for a user stops that player instead (see the
  stream slots in `controllers/player_queues/README.md`). The slot
  frees the moment an item's audio has *fully arrived* — the buffer's fill closes the
  provider stream at EOF, which tears the run down, and the fill-complete hook starts
  fetching the next queue item right away, so the engine's ~1.1x delivery surplus
  carries over from one item to the next. The queue only chains that fetch from the item
  the player is reading, so the fills cannot run ahead of the player on their own. A
  continuation that a seek replaced (an audiobook's next chapter) ends with
  `StreamSupersededError` instead of taking the run back.
- **The Spotify app can see the run.** While an item plays, the engine shows up in the
  Spotify apps as the device "Music Assistant Playback", and the app can pause, play,
  seek, skip and change its volume. The engine's volume is put back at 100 whenever it
  reports another one, so the volume control in Music Assistant stays in charge. "Next"
  in the app ends the run cleanly, which ends the item early and lets the queue move on.
  Playing on the account from another device takes the device over (the engine reports
  itself no longer active): that fails the item being streamed and stops the queue. A
  pause from the app or Web API stalls the stream, so the run stops the queue once the
  pause has lasted 2 s. Play in Music Assistant resumes at the same position; play in
  the Spotify app does not.
- **The account is released after the last run.** However a single-track run ends (stopped,
  sent `deactivate` first, or done with its item), a Spotify app opened after it lists every
  device as unavailable, until the account is used in the ordinary way again. The Web API
  and the engine's own reports show nothing of it: only a real app that was closed and
  opened again does. So once 5 s pass with no new run (`_ACCOUNT_RELEASE_DELAY_S`), an
  engine without `--single-track` signs in with the same data directory, takes the account
  over (`activate`), and lets it go (`pause`, `deactivate`), playing nothing. It does that
  only when Spotify confirms that no device plays the account or holds it paused
  (`GET me/player`), so it never takes the music from a phone. A new run calls it off, or
  ends its engine first, as both need the data directory. No release follows a run that lost
  the account to another device, as playing there clears it too.
- **A queue asks before it takes the account from another device.** Before a run starts,
  `playing_elsewhere` asks Spotify where the account plays (`GET me/player`, within 2 s)
  and names the device when it plays right now and is not "Music Assistant Playback". The
  streams core then plays the item from another account or source the user may use. The
  `playing_elsewhere` option decides what happens when none is left: take the account over
  (the default), or leave it playing and refuse the item, naming that device. Taking over
  with nothing else left needs no answer, so a home with one account and no other music
  service sends no request. No answer, a rate limit or nothing playing (204) lets the run
  start. While a run is up, and for 10 s (`_ACCOUNT_HELD_GRACE_S`) after one that played
  and did not lose the account, Music Assistant itself is the device, so nothing is asked:
  that covers the moment between two items of a queue. Librespot never takes the account
  over and is never asked about it.
- **The engine must not crossfade**: Music Assistant mixes the boundary itself from the
  tail it holds back, which is what keeps waveforms, beat grids and light sync aligned
  with what is heard — a fade baked into the bytes would shift every track's start
  against its analysis. It also means smart fades work on Spotify audio. Crossfade is
  written off in the prefs before every spawn, and a single-track run has no next track
  to fade into, whatever the account's own Spotify playback settings say.
- **Pacing**: the capture FIFO is reader-clocked — how fast it is read *is* how fast
  the engine plays, because the pipe sink applies no rate limit of its own (read
  unpaced, PulseAudio renders silence rather than pushing back, and the run runs
  off the end of its content). It is read at **1.1x** with a small (1s) initial burst,
  both ear-tested: the surplus is the lead a boundary's crossfade is built from and what
  covers the start of the next run, while a large burst window is unpaced and audibly
  destabilizes track starts. Do not add ffmpeg-side pacing on top of this. The pacing
  clock restarts after any gap instead of making it up, since catching up would mean
  exactly that unpaced burst. What is read and dropped (see below) is paced too, without
  the burst, which is left to the audio after it.
- **The FIFO's capacity adds to that burst**: PulseAudio fills an empty FIFO as fast as it
  can, so what it holds is asked of the engine on top of the burst at every start and
  seek. Linux sizes a pipe in memory pages, which on a host with 16 KB pages (e.g. a
  Raspberry Pi 5) is four times as much and more than the engine delivers in time: the
  shortfall ends up as silence in the audio. `PipeSink` therefore sets one capacity for
  every host, 64 KB or about 0.2s.
- **Backpressure is the cushion's**: the FIFO holds well under a second, so the reader
  drains it continuously into a small bounded cushion the item stream consumes. A full
  cushion — the item's buffer is at its memory-tiered capacity — suspends the capture
  sink, which pauses the engine; space resumes it.
- **The sink runs from the spawn**: Soloist 2 opens its audio stream corked and only goes
  from `buffering` to `playing` once the sink asks for audio. Holding the sink back
  until the engine plays leaves the two waiting on each other, so the sink is never
  suspended for the engine's sake, only for a full cushion and around a seek. The capture
  is read from the spawn on, and what the sink renders while there is no audio for the
  stream is dropped: everything before the engine reports its item, and the zeros it
  pads with while the engine reports `buffering` or `paused`. Padding is dropped in whole
  frames, so the item keeps its frame grid, and padding of a loading engine counts
  towards the stall timeout, so an engine that never recovers still fails the item. A
  short bounded trim (`_MAX_LEAD_TRIM_S`) takes the silence left before the first sample.
- **Delimiting**: the item ends when the engine is done with it — it reports `idle`,
  exits, or wanders on to another item — and the capture then reads only silence: that
  is the sink padding. About 2 s before its end the engine reports `buffering` while the
  rest of the item still renders, so in an item's last seconds (`_TAIL_ZONE_S`) silence
  is the item's own. The exact length the engine gives in its `playing` report (to the
  millisecond; other reports may round it to whole seconds) settles the rest: silence
  past it is padding and is dropped, and a silent ending that the exit cut short is filled
  up to it (at most `_MAX_END_PAD_S`). Audio is never cut by that length, and an ending
  that sounds gets no silence added, so the tracks of a gapless album meet sample to
  sample. The same length is reported to the streams core as the length of the stream.
  The delivery is validated: a non-zero exit fails the item whatever it played, a clean
  exit with no audio is Spotify refusing the item (unavailable to the account or region),
  and a clean exit part-way is the Spotify app skipping it, which is no error. Exit code
  10 (expired build) triggers a forced binary refresh.
- **Normalization**: exactly one of the two normalizes, and a provider option decides
  which. On (the default) the engine's own normalizer is enabled and the provider
  declares `delivers_normalized_audio(streamdetails)` for the item its run is serving,
  which makes the streams core skip normalization for it — any other item gets
  the configured answer instead, since a run says nothing about anything else.
  Spotify uses values computed over its whole catalogue and will not push a quiet track
  past its remaining headroom, and MA correcting that again would be normalizing twice,
  the second time against a measurement of Spotify's own output.
  Skipping also means the loudness analyzer declines the stream, so no measurement is
  stored: a value measured on one backend's output can never be applied to the other's,
  with no erase step needed. Off, `audio.normalize_v2=false` is written and MA measures
  and normalizes exactly as it does for any other source.
