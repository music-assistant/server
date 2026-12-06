# Pandora provider

Music provider for Pandora, on the JSON API of its web player. Every account gets its stations
as dynamic radio. An account whose login carries the `onDemand` flag also gets catalogue search,
album listings and playback of any track it is entitled to.

## Layout

- `provider.py`: login, the API client, stations, search, catalogue lookups and ratings.
- `fragments.py`: the fragments a station is served in, and when a new one is due.
- `streaming.py`: `PandoraStreamingManager`, which resolves and streams on-demand tracks.
- `parsers.py`: turns Pandora payloads into media items, without any I/O.
- `helpers.py`, `constants.py`: headers, error mapping, endpoints and limits.

## API requests

All requests to the API go through one throttler per instance, as Pandora limits the account.
The requests for audio bytes go to Pandora's CDN and are not throttled.

A 429 holds the requests of the instance back for as long as Pandora asks, or half a minute.
Requests for playback go out during a cooldown of up to a minute, as the throttler lets them.

Pandora allows one stream per account, so `max_concurrent_streams` is 1. In practice the stream
goes to the device that asked for a track last: playing or preloading an on-demand track stops
another device, which is how one account is meant to work.

When Pandora reports a stream violation, the provider forces a takeover (`playbackResumed`) and
retries in two cases: starting a station (its first fragment), and looking a station up by id,
which happens before it starts. Every other request ends in an error instead, so that nothing but
a station the user asked for stops another device: listing the stations for library sync, browse
and search, rating a track or clearing a rating, a later fragment, an on-demand track, a catalogue
search and a catalogue lookup. The "Take over stream" button forces a takeover at any time.

## Stations

Pandora hands out a station in fragments of about four tracks, each with a signed audio URL that
expires. A station session keeps the last few fragments. Only the newest one is played from; the
older ones keep queue history resolvable and hold the tokens needed to rate a track.

A track is played from a live fragment when one holds it. Otherwise an on-demand account resolves
it through the streaming manager, and any other account gets an error that says why.

## On-demand playback

`PandoraStreamingManager` asks `playback/source` for a URL, and for a key when the audio is
encrypted with a repeating XOR. Encrypted audio is fetched in ranges and decrypted while it is
passed on to ffmpeg; it is not kept. The URL and key stay in `StreamDetails.data`, which is never
serialized. An expired URL is refreshed and the stream resumes at the byte it had reached.

## Catalogue ids

Tracks, albums and artists have catalogue ids: `TR:`, `AL:` and `AR:`. A fragment only carries
the track's, so an on-demand account looks up the rest with one annotate request per fragment.
The records are kept on the fragment, and a failed or slow lookup does not stop the station;
a login that is refused does.

Without those records, a station album is keyed by the id of its track and an artist by name.
Library rows of accounts without on-demand, and those stored before catalogue ids were used, hold
these ids. Both forms keep resolving, the track-keyed album for as long as a retained fragment
holds its track. Existing rows are not rewritten: finding their catalogue ids would take requests
per row. The same album can therefore have a mapping of each form.

Search, album listings and single lookups are cached as raw responses, and the provider checks the
entitlement before that cache. The music controller keeps search results of its own in front of
it, so a search may still list tracks after an account lost on-demand; playing them is refused.
That refusal and the one for listing an album are no `MediaNotFoundError`, which would mark the
library item unavailable, unless the instance never had on-demand since it was loaded. There a
refused station track is one: the queue only skips such an item for good, and with more expired
tracks than it tries in one start a station would not get going again.

Tracks whose `hasInteractive` is false cannot be played. They are left out of search and album
listings and are unavailable when looked up. Only search names a disc number, so tracks carry none
and a multi-disc album is listed by track number. Listing an album takes at most two requests.

A search whose catalogue part fails raises, stations included: the music controller keeps a
returned result for a day, and one without tracks would hide them all that time.
