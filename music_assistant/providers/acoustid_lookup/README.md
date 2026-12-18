# AcoustID Lookup

An audio analysis provider that identifies tracks by their sound. It fingerprints the first two
minutes of a track with Chromaprint, looks the fingerprint up at AcoustID and stores the
MusicBrainz recording it matches. Local files are analysed always, streaming tracks only when the
setting allows it.

## When a track is analysed

A track is analysed once, when it plays or in the nightly background scan. It is skipped when its
library track already has a MusicBrainz recording id or an ISRC (those are stored as its result),
and when an earlier lookup found no match less than 60 days ago: AcoustID keeps growing, so a
no-match is tried again after that. A no-match is stored at a version below the current one, so
the background scan keeps offering the track and the provider decides whether the wait is over.

## Picking the recording

One fingerprint can be linked to several recordings, sometimes by a single wrong submission, and a
live or acoustic take often shares its fingerprint with the studio recording. The lookup answer is
read in this order of trust:

1. The library title of the track must match the recording title (ignoring case, punctuation and
   versions such as "Remastered"). Without a match there is no result.
2. Among matching recordings: the one on a release named like the library album, then the one most
   submissions link to the fingerprint, then the one on the most releases.

A track named by its file only (its only artist is `[unknown]` and its file holds no title tag, so
its title is the file name) cannot pass the title check. For such a track, when no recording
matches its title, the answer still names it when all of these hold:

- only results scoring at least the configured minimum score count, and of their recordings only
  those with a title, artists, a MusicBrainz length within 8 seconds of the track (the tolerance
  the MusicBrainz release matching uses) and at least two submissions;
- at least one recording counts, and all counted recordings agree on one title (versions ignored)
  and one artist credit;
- the pick is the one most submissions back, then the one on the most releases.

A wrong name is worse than none, so any disagreement leaves the track unmatched. A no-match stored
before a track could be named this way does not hold back an unnamed track: it is tried again once.

AcoustID sometimes answers with a recording that holds only its id, without title, artists or
length. For a track without a known artist (with or without a title tag), the lookup asks
MusicBrainz for the names of such recordings first: those with at least two submissions, in results
scoring at least the minimum score, at most five per track. Their title, artist credit (the names
as credited) and length are filled in as AcoustID would give them, and the rules above then decide
as for any other recording, so a completed recording that disagrees with the others blocks the
name. A recording MusicBrainz does not know stays without names. When MusicBrainz cannot answer
for now, the track gets no result and no no-match, so the next scan tries it again. The details
request is the same one made after a match, so its answer comes from the cache then.

## After a match

The recording id, the AcoustID id and the ISRCs MusicBrainz knows for the recording are written to
the library track. The release groups of the matching recordings are stored with the result; once
at least half of an album's tracks are analysed and they agree on one, it becomes the album's
release group (with a direct MusicBrainz search as fallback). With "write tags back" on, the
identifiers are also written into the file.

The music provider the track comes from is then told what the track was identified as: the
recording's title, artists and ids (`MusicProvider.on_track_identified`). The library track keeps
its own title and artists; the source decides whether to use them. Local files uses them to fill
the gaps of a file's tags. This provider never writes a title or artist into a file.
