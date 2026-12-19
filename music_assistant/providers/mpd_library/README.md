# MPD Library

Puts the music library and the stored playlists of an MPD (Music Player
Daemon) server into Music Assistant, playable on any player. It is a music
provider with its own domain, next to the `mpd` player provider, which
plays Music Assistant's streams on MPD.

## Two sources

MPD has no command that hands out the audio of a song (only pictures,
through `albumart` and `readpicture`). So the provider takes two things
from two places:

- **The library's content** comes from MPD: tags, durations, stored
  playlists, pictures, and the notice that the database or a playlist
  changed (`idle`).

  MPD has read the tags already, so the provider reads no file itself. That
  is the difference from the Local files provider, which scans every file,
  slowly over NFS or SMB, and only knows what the files carry.

- **The audio** is read from MPD's music directory, set up as either
  - a folder Music Assistant can see (`local`): the same machine or a mount
    of the directory. Streams are `LOCAL_FILE`, opened through
    `open_local_file`, which refuses anything that resolves outside the
    folder (`open_real_path` of `helpers/security.py`). Unlike Local
    files tracks, they are not analysed in the background.
  - a web server that serves the directory (`http`): streams are `HTTP`, at
    the base URL plus the percent-encoded song uri. That URL only goes into
    `StreamDetails`, never into a media
    item.

The setup flow checks the choice with a real song of the database: the file
must be readable below the folder, or fetchable below the base URL. On
MPD's unix socket, MPD reveals its `music_directory` (`config`), which
fills in the folder.

## IDs

MPD knows songs by their uri and nothing else, so the other IDs are made from tags:

- track: the song uri (`Artist/Album/01.flac`); an http(s) URL in a stored
  playlist is a track with the URL as ID, streamed as is. Any other URL in a
  playlist, such as `file:///etc/passwd`, is left out: streamed as is, it
  would read a file outside the music directory.
- album: album artist (else the first of the parsed artists, so
  `Singer feat. Guest` is on Singer's album) and album name, each
  percent-encoded, joined by `/`. This is how MPD clients group albums;
  albums are not split by folder. A lookup finds the songs with the album
  name and keeps those that make the same ID.
- artist: the name, as the tags give it after splitting (`A feat. B` is two artists).
- playlist: the name of the stored playlist.

The song tags are read through `AudioTags`, the class the Local files
provider reads file tags with, so artist splitting, MusicBrainz IDs and
track and disc numbers come out the same.

## Sync

The base sync of `MusicProvider` does the work. The library listings walk
the database with `find` and `window`, a page of `SYNC_PAGE_SIZE` songs at
a time (`listallinfo` can overflow MPD's output buffer on large libraries).
Each track mapping carries the song's `Last-Modified` in `details`, so an
unchanged song is not written again. The library sync only adds new tracks
and merges into stored ones, which keeps their old name and artists, so a
track sync first reads the stored `details` (one query) and writes a song
whose `Last-Modified` changed again from scratch (`overwrite_existing`). When `db_update` changes during a
walk, the walk reports itself incomplete, so the sync removes nothing, and
a new sync is planned.

Listings that can be long (the database walk, finds and searches, playlists,
folders) let other tasks run for every song they read, also for the songs a
caller skips; finds and searches are fetched a page at a time, so a lookup
reads on until it finds what it looks for.

A second MPD connection waits in `idle` for `database` and
`stored_playlist` changes and plans a sync of the media types that changed,
`SYNC_DEBOUNCE` seconds later, so a running MPD update can settle. When
that connection had to be opened again, a sync is planned too, as changes
may have been missed, and the command connection is dropped, as it most
likely broke as well. This connection sends no command before its `idle`:
python-mpd2 can miss the loss of a connection that is lost right between a
command and the idle that follows it, and would then wait forever.

## Pictures

An album's image is `album:<album id>`: `albumart` (the cover file of its
folder) of one of its songs, else the embedded picture (`readpicture`). A
track without an album has the song uri as image, embedded picture first.
MPD answers whether there is a picture only when asked, so the image is
always set and resolves to None when there is none.

## Playlists

Stored playlists can be created, extended, reordered (`playlistmove`) and
cut down when MPD lets this client do so (`playlistadd` among its
`commands`). MPD has no command that creates an empty playlist: one song is
added and removed again. Removing a playlist from the library does not
delete it on MPD.

## Connection

MPD accepts a client without the right password and only refuses its
commands, so a new command connection reads `stats` first: a refusal
reports a missing or wrong password.

Commands go over one connection; when MPD closed it (its
`connection_timeout`), the command opens a new one and is sent again once.
A command without answer in `COMMAND_TIMEOUT` drops the connection, and
fails with `ProviderUnavailableError`. MPD 0.21 is the oldest version that
works, for the filter syntax and `window`.

## Tests

The tests in `tests/providers/mpd_library` run against a real MPD, started
for each test on a copy of a small generated music directory with awkward
names. They are skipped when MPD or ffmpeg is not installed, except in CI
(`CI` set), which installs both: there a missing one fails them.
