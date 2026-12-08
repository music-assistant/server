# Local files

Reads a folder of audio files into the library: music, audiobooks, podcasts or sound effects,
one content type per source. The cloud sources (Google Drive, OneDrive, Yandex Disk) and WebDAV
are subclasses that replace how a folder is listed and how a file is read.

## Layout

- `__init__.py`: the provider: the sync, and the parsing of tracks, albums and artists.
- `missing_tags.py`: what the tags of a file leave out, worked out from the other files of its
  album and folder.
- `file_names.py`: the title, artist and track number the names of a folder's files give.
- `cue.py`: CUE sheets, which split one audio file into tracks.
- `helpers.py`: folder walking, path handling and the matching of folder names to albums and
  artists.
- `parsers.py`: `album.nfo` and `artist.nfo` reading.

## How a file becomes a track

A sync walks the whole folder and reads only the files that are new or changed since the last
sync, by the checksum stored on the track's provider mapping. The tags of a music file make the
track, its album and its artists; the file path is the track's id. An album is identified by its
folder when a folder matches the album name, otherwise by its album artist and name. An artist is
matched to a folder of the same name where there is one. `album.nfo`, `artist.nfo` and the images
in those folders add metadata, and a change to one of them reads its album again.

## When tags are missing

What the tags say always wins. A gap is filled from the album as a whole, never from one file
alone: the album is every audio file in the album folder (including its disc subfolders) that
names the same album, or the files in the track's own folder when no album folder matches.

A track without an album artist tag gets its album artist in this order:

1. the one album artist of the album folder's `album.nfo`;
2. Various Artists, when every track of the album is flagged as a compilation;
3. the main artist of all tracks: the first track artist, or an artist every main artist starts
   with ("Queen" for "Queen" and "Queen & David Bowie"); a duet keeps its own track artist;
4. with several main artists, Various Artists when no two artists share a disc and track
   number (without a disc tag, the folder of the file is its disc); when they do, the folder
   holds a same-named album for each artist, and each artist's tracks become an album of their
   own.

A music file without a title, artist or track number tag gets it from its name (the file name
without its extension), judged together with the names of the other files of its folder that miss
one of these tags. Each name only fills the fields its tags leave out:

- a number at the start of all names (`01 - `, `01. `, `01_`, `01 `, or `1-01 ` for disc and
  track) is the track number, and else a number at their end (`Track 01`, which stays in the
  title). The numbers must not repeat on a disc. A number that could as well start a name must
  also fit the number of files (at most 10 above it): one of three digits, or of two digits with
  just a space behind it. One digit and a space is never a track number. So `50 Cent - …`,
  `311 - …` and `3 Doors Down - …` keep their number in the name, and the tracks `02 - …` and
  `14 - …` kept from an album keep their track numbers;
- after a track number, `Artist - Title` gives the artist and title only when all names hold the
  ` - ` and their titles differ (not when every name ends in ` - Live`, and not for one name
  alone); otherwise the rest is the title;
- without a track number, each `Artist - Title` name is split on its first ` - `. A bare number is
  never an artist, and a name without ` - ` is only a title;
- underscores count as spaces in a name without spaces.

The album artist above is worked out from these artists and track numbers as well, so a track
number in a file name is never taken for an artist.

An album follows its files. When a sync finds a file added, changed or removed, it reads again
the other files without an album artist tag that name the album the file named before or names
now, in that folder and in the other folders of the album, so the whole album takes the album
artist its files give it now. It also reads again the files of that folder whose names now give
another title, artist or track number.

A changed file also takes back what it no longer gives: its track leaves the album it no longer
names, and loses its track number on the album when the file gives none. Both hold only for an
album no other source provides and a track with one file, since otherwise another source or file
may be what placed or numbered the track.

What each file says about its album is cached per folder with the file's checksum, so a folder is
read in full once and afterwards only for its new and changed files. During a sync the tags of a
file are read once, for both its own track and the album of its folder. A folder is only read for
a file without an album artist tag, and for a file without a title, artist or track number tag
whose name starts or ends with a number: any other name says the same whatever its folder holds.
