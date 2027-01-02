# Audible

## Listening progress

Progress moves both ways between the Audible app and Music Assistant.

- **From Audible:** the library sync marks finished books as played and sets the position of started
  ones. Audible's own time goes along, so the music controller keeps whichever progress is newer.
  Starting a book asks Audible for its position once more, so playback does not wait for a sync.
- **To Audible:** playback reports its position. Marking a book as unplayed sends position 0.

Only books that were started, finished or already have progress in Music Assistant are looked up, in
batches.

Audible has no known way to clear the finished state of a book. Music Assistant therefore remembers
when a book was marked as unplayed, and ignores what Audible recorded before that.

A finished book with a position well before its end counts as a second listen, but only when Music
Assistant already holds progress for it. Otherwise it was marked as finished in the Audible app.
