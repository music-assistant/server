# Local files

Reads a folder of audio files into the library: music, audiobooks, podcasts or sound effects,
one content type per source. The cloud sources (Google Drive, OneDrive, Yandex Disk) and WebDAV
are subclasses that replace how a folder is listed and how a file is read.

## Layout

- `__init__.py`: the provider: the sync, and the parsing of tracks, albums and artists.
- `missing_tags.py`: what the tags of a file leave out (album artist, album, artist), worked out
  from the other files of its album and folder, and whether a folder of files without album tags,
  or an album with gaps in its tags, is a MusicBrainz release.
- `folder_release.py`: the MusicBrainz release a folder or album is, as stored, and the gaps it
  fills in the tags of its files.
- `file_names.py`: the title, artist and track number the names of a folder's files give.
- `identifications.py`: the recordings the files were identified as by their sound.
- `cue.py`: CUE sheets, which split one audio file into tracks.
- `helpers.py`: folder walking, path handling and the matching of folder names to albums and
  artists.
- `parsers.py`: `album.nfo` and `artist.nfo` reading.

## How a file becomes a track

A sync walks the whole folder and reads only the files that are new or changed since the last
sync, by the checksum stored on the track's provider mapping. The tags of a music file make the
track, its album and its artists; the file path is the track's id. An album is identified by its
folder when a folder matches the album name, otherwise by its album artist and name. The album
carries the audio format of the file it was parsed from, which tells two folders of one album
apart (a stereo and a 5.1 copy). An artist is matched to a folder of the same name where there is
one. `album.nfo`, `artist.nfo` and the images in those folders add metadata, and a change to one
of them reads its album again. The album of a changed file is written to the library once per
album, after the sync has read all its files.

A track whose file is not found when it plays is marked unavailable. The next sync that finds the
file marks it available again, also when the file itself did not change.

The star rating in the tags of a music file is stored on its track (`metadata.rating`, 0.5 to 5.0
in half stars). When the source is set to use the ratings, a sync also turns them into a like, a
dislike or, for a rating in between, nothing, for the owner of the source or else every user it
serves. Only a sync does this, never reading a single file to show or play it:

- a rating only fills in a state for a user who has none, so it never overrides what a user chose;
- a changed file whose rating differs from the one stored on its track is the exception: whoever
  rated the file changed their mind, so the state follows the new rating, also over a like set in
  Music Assistant, and a rating in between clears it;
- a file without a rating, or one whose rating was removed, changes nothing;
- a track with more than one local file, or one that a media server which gives ratings
  (`provides_ratings`) holds too, keeps to filling in, as it can not be told which of them gave
  the stored rating;
- reading a single file that changed since the last sync, as a refresh of its library track does,
  keeps the stored rating and checksum when the file is rated otherwise. The next sync then reads
  the file as changed and brings the new rating in together with its like.

CUE sheet tracks have no rating, since the rating in the tags is that of the whole audio file.
Neither have the tracks of the cloud sources and WebDAV: ratings are read with mutagen, which needs
the file itself.

A `.lrc` file with the same name as a music file gives the track its synced lyrics, ahead of
synced lyrics in the tags. When it carries enhanced LRC word timings (`<mm:ss.xx>` inline tags),
those become word-by-word lyrics too. Adding, changing or removing one reads its track again.

## When tags are missing

What the tags say always wins. A gap is filled from the album as a whole, never from one file
alone: the album is every audio file in the album folder (including its disc subfolders) that
names the same album, or the files in the track's own folder when no album folder matches.

A music file without an album tag takes the album of the other files of its folder when both
hold:

1. at least one other file of the folder has an album tag, and all files there that have one name
   the same album (compared ignoring case and punctuation);
2. that album is tied to a folder, the file's own folder or its parent, the way a tagged file's
   album is: by name (exact, a validated `album.nfo`, or relaxed). An album without a folder of
   its own (identified by album artist and name) does not count.

The file then takes the album of one of those files (the first by path) exactly as that file
gives it, so it lands on the very same album as its neighbours, with the same album artist and
album details; its disc and track number stay its own. Such a file never counts for the album
artist below, whatever its own artist is. A folder of loose singles, or one whose files name two
albums, gives no album, and neither does the root folder.

A folder of music files of which none has an album tag is recognised as an album when MusicBrainz
has a release whose whole track list is exactly the files of the folder. A folder is asked about
together with its disc folders, the subfolders whose name starts with a numbered CD, disc or DVD
(`CD1`, `Disc 2`, `CD 02`, `Disc 1 - Title`): an album on several discs is one question, stored at
its album folder. Only a folder other than the root, with at least two audio files, no CUE sheet and
no unreadable file, asks; a disc folder directly under the root and a folder whose name numbers a
disc elsewhere (`Album CD1`, `Jazz (Disc 2)`) never do. A volume, as in `Hits Vol. 2` or a `Volume
2` subfolder, belongs to the album name. The folder name is only the search key, never the witness:
the album name is the folder name without a year in front or behind and without the artist of an
`Artist - Album` name. The artist is the main artist the files share; when they name none, the
artist of the folder name, else the name of the parent folder (asked once more without an artist
when that gives no match). Files of several main artists ask without an artist. Each file pairs with
a release track by its title (its tag, else its file name), duration, disc (its tag, else its file
name, else the number of its disc folder) and track number. A folder with one file too many or too
few gets nothing.

An album its tags name is looked up the same way when its tags leave a gap: a file of it without a
title, artist or track number tag, or no album artist tag on any of its files while their main
artists differ (which would make it a Various Artists album, or an album per artist). An artist tag
that names several artists ("A & B") is no gap. The album is the files of one folder and its disc
folders that name it, with the files of those folders without an album tag that take it from their
folder; a folder may hold several albums, each asked on its own. The same folders and files ask as
above, at least two files, and the album is searched by its album tag and the main artist its files
share, without an artist when they differ. An album whose files have all these tags is never asked.

The files of a matched folder or album are then read as if they carried the release in their tags,
filling only what their tags lack: the album (the release title, for a file that has no album tag
and takes none from its folder), its year, the album artists of the release with their MusicBrainz
ids, the release group id, the release id only when no other edition fits as well, and the title,
disc number, track number and recording id of the paired release track for a file without them, with
its release track id under the same condition as the release id. A title read from a file name gives
way to the title of the release track, and the album artists of the release to the one album artist
an `album.nfo` of the album folder names.

The track artists follow the credit of the paired release track (its own, else that of its
recording), for a file without MusicBrainz artist ids. A file without artist tag takes the
credited artists. An artist tag that names the credited artists one by one keeps its names, and
one that is the credit written as one text ("Brian Eno & David Byrne", compared ignoring case,
accents and punctuation) becomes the credited artists. Either way each artist gets its MusicBrainz
id and sort name. A band such as "Earth, Wind & Fire" is credited as one artist and so stays one.
An artist tag that says anything else stays as it is, without ids. The usual album parsing does
the rest, so all files of the folder land on the same album.

The outcome of a folder or album, a release or none, is stored with a fingerprint of the question
(the search keys and the track of every file, named by its path in the album folder, such as
`CD1/01.flac`); an album of several files that leaves no gap is stored as no question, a loose file
stores nothing. It holds until the question changes; a folder or album without a release is also
asked again when "read all files again" runs. MusicBrainz is only asked during a sync, at low
priority, when the MusicBrainz provider is loaded and online metadata is enabled. A sync asks again
for a folder whose question changed: one with a file it reads without an album tag, one a file went
from, a matched one a file came to, and, after its walk, the folders of library tracks without an
album that have no current outcome, which is how an existing library is recognised. It asks for an
album when it reads a file of it whose tags may leave a gap (one without an album artist, title,
artist or track number tag), and again for an album asked about before that a file it reads or found
removed names or named. A file in a disc folder counts for its album folder, so a change in one disc
asks the whole album again. A file whose tags leave no gap only counts for an album asked about
before; for any other album it asks nothing, and is read again in the same sync when another file
gives that album a release. After its walk, a sync also settles the albums without an outcome in the
folders of library albums by Various Artists that were read for an album artist, which is how an
existing library gets the album artists of its compilations; an album that only lacks titles,
artists or track numbers follows when one of its files changes, or when "read all files again" runs.
A release stored without the titles and artists of its files stays valid, and is asked once more
when a sync reads a file of its folder. When the outcome of a folder or album changes, all its files
that did not take it yet are read again in the same sync.

When MusicBrainz cannot be asked, asking stops for the rest of that sync. A folder or album whose
question is the one its release answers keeps that release. Any other gets nothing for the files
that sync reads, while its other files keep what they had, and it is stored as still to ask: the
next sync that can ask MusicBrainz asks for it, also after a restart, and reads its files again when
the answer differs from what they have. Outside a sync only a stored outcome counts.

A music file without any artist (no artist tag, and none in its file name) takes the album artist
of its album as its track artist, when that is one artist, not Various Artists, and the album's
artist folder is named after it (the folder the album artist is matched to).

A track without an album artist tag gets its album artist in this order:

1. the one album artist of the album folder's `album.nfo`;
2. the album artists of the MusicBrainz release its album was matched to;
3. Various Artists, when every track of the album is flagged as a compilation;
4. the main artist of all tracks: the first track artist, or an artist every main artist starts
   with ("Queen" for "Queen" and "Queen & David Bowie"); a duet keeps its own track artist;
5. with several main artists, Various Artists when no two artists share a disc and track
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
now, and the files without an album tag that take that album from their folder, in that folder
and in the other folders of the album, so the whole album takes the album artist its files give it
now. It also reads again the files of that folder whose names now give another title, artist or
track number, and its files without an album tag when the folder gives another album, or none, now.

A changed file also takes back what it no longer gives: its track leaves the album it no longer
names or takes from its folder, and loses its track number on the album when the file gives none. Both hold only for an
album no other source provides and a track with one file, since otherwise another source or file
may be what placed or numbered the track.

What each file says about its album is cached per folder with the file's checksum, so a folder is
read in full once and afterwards only for its new and changed files. During a sync the tags of a
file are read once, for both its own track and the album of its folder. A folder is only read for
a file without an album artist tag, for a file without an album tag outside the root folder, for
a file without a title, artist or track number tag whose name starts or ends with a number (any
other name says the same whatever its folder holds), for such a file outside the root folder while
MusicBrainz may be asked, and for a file of an album MusicBrainz was asked about. Outside a sync,
a file without an album tag reads its folder only when the folder's cached summaries say it may
give an album, so a folder of thousands of loose files is not read for each of them; a folder that
gives an album since its last read gives it to its files in the next sync.

## Files identified by their sound

An audio analysis provider such as AcoustID can identify a music file by its sound and tells the
source which MusicBrainz recording it is, with its title, artists and ids. The source keeps that per
file path (persistent, so it survives a cache clear) and uses it every time it reads the file, to
fill only what the file lacks. The order of trust is the tags, then the MusicBrainz release of the
folder, then the identification, then what the file and folder names give:

- the identified title is used when the file has no title tag and the release gives none; it
  replaces a title taken from the file name, and keeps the version that name gives (`(Live)`);
- the identified artists, with their MusicBrainz ids, only when the file would otherwise get no
  artist at all (`[unknown]`);
- the recording id and AcoustID id when the tags have none, and the ISRCs of the recording when
  the file's recording id is the identified one.

A title tag that names another song than the identified title (compared ignoring case, punctuation
and versions) makes the file ignore its identification entirely, ids included. A file whose tags
hold a title, an artist and a recording id has nothing to fill, so its identification is not read.

A file whose library track had no artist when it was identified is read again in the next sync, so
its track gets the identified title and artists; the files to read are stored, so this also holds
after a restart, and each is read once for it. Any other identified file takes its identification
the next time it is read for another reason. The identification of a removed file is dropped, and
all of them are when the source is removed. CUE sheet tracks are named by their sheet and keep none.

An identification is kept with the length of its file. Tags can change without the audio changing,
but audio of another length at the same path is another file, so its identification is dropped.

## How files become an audiobook

A source with audiobooks reads a book from one file or from a folder of files. A single file with
embedded chapters is a book of its own, stored with the checksum of that file.

Any other book is a folder of chapter files. Its book folder is the folder that holds the files,
together with its disc folders, the subfolders whose name starts with a numbered CD, disc, disk or
DVD (`CD1`, `Disc 2`), so a book split over discs is one book. A volume or part folder (`Vol. 2`,
`Part 1`) holds a book of its own, and so does a disc folder directly under the root. A file whose
album tag differs from the book's and that has a title tag is another book in the same folder.

The chapters follow the disc and track number tags when every pair is unique. Otherwise, when the
track numbers start again without disc tags or the files have no track tags, they follow the file
paths, with numbers in numeric order (`Part 2` before `Part 10`, `CD2` before `CD10`). The first
file in that order that its own tags do not mark as a later chapter holds the book, and its path is
the book's id. Every other file of the book raises `IsChapterFile` when it is read, so it is no
book of its own and the sync removes a book stored for it before. The album tag names the book;
without one, a file without a track tag gives its title, and otherwise the book folder its name.

The sync reads a book folder with new or changed files as a whole: every file once, then it finds
all books in those tags, and only then it stores them. When a file or a disc folder can not be
read, no book of that folder is stored and the next sync tries its new and changed files again. A
file that is gone is removed from the library as usual, unless a new file of the same name (`Part
1.m4b` for `Part 1.mp3`) can take its place once it is read. A part that was stored as a book of
its own before the other parts arrived gives its library item to the whole book when both have the
same name and author: the item gets the length, chapters and path of the whole book, and everything
else on it stays. Otherwise the part keeps an item of its own, and playing that plays just its
file.

A book of several files is stored with the signature of its book folder and disc folders, their
audio files and artwork, so a change to any of them, on any disc, reads the folder again. The
signature is stored last, so a sync that stops halfway reads the folder again too. In a folder
without such a book, the chapter files that belong to no book (a `Part 2` without a `Part 1`) are
kept in the cache with the signature, so they are not read in every sync.

The chapters (position, start and end) are stored with the book, while playback takes the list of
chapter files from the cache and makes it again when that has expired. So a change to the chapter
order must read the stored books again, once: the hidden `*_reparse_done` config values of the
source mark which of those one-time reads are done.
