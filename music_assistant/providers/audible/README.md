# Audible

An hourly background job imports audiobook progress from the Audible app into the listener's
Music Assistant history. It looks up only books in that account's synced library, using batches on
the existing low-priority Audible throttler. It uses the configured source owner. For a shared
source, it uses the one enabled personal user if that is the only one and can see the source. An
account with an ambiguous owner waits until an owner can be resolved.

An import uses Audible's original timestamp and the existing Music Assistant progress API. It
defers books playing in a queue and keeps newer local progress. Existing history retains its
playback speed and identity. Playback compares Audible timestamps at the same one-second
precision as the import. In-progress items appear in the existing In Progress row.

The import ignores missing or future timestamps and reports older than 180 days. Music Assistant
matches progress to the listener's most recent playlog entry for the book. Provider-originated
history updates stay in Music Assistant.
