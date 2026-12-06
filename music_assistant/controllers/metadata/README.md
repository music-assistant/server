# Metadata Controller

This package owns Music Assistant's metadata management: enriching library items with metadata from the music and metadata providers, resolving and serving images, and looking up artwork for radio streams. Per-method behaviour lives in the docstrings; this file covers how the package is structured and the cross-cutting design decisions.

## Package Layout

The `MetaDataController` is composed from a set of mixins, each in its own module, mirroring the Player Controller (`controllers/players/`). All behaviour is reachable on the single controller instance; the split is purely for organising a large surface.

- `controller.py` — the `MetaDataController` itself: lifecycle, config entries, preferred-language handling, the public enrichment entrypoint and the scheduled maintenance tasks. Combines the mixins below with `CoreController`.
- `images.py` (`ImageProxyMixin`) — image resolution, the opaque image-id system, thumbnail rendering/caching, the `/imageproxy` endpoint, palette extraction and custom image storage.
- `radio.py` (`RadioArtworkMixin`) — resolving radio-stream artwork by matching the station's now-playing metadata against the library and MusicBrainz/online providers.
- `enrichment.py` (`MetadataEnrichmentMixin`) — the per-mediatype routines that merge provider metadata into library items.
- `helpers.py` — pure functions that don't need the controller instance.
- `constants.py` — shared constants (config keys, cache categories, task ids, the locale map and imageproxy tunables).
- `strings.json` — translatable strings for this core module (the `manifest` name/description shown in the UI). It is only discovered because the controller lives in its own folder: `scripts/build_translations.py` concatenates each `controllers/<domain>/strings.json` into the source catalogue under the `core.<domain>` namespace.

## Design Notes

- **Image ids / imageproxy.** Images are addressed by an opaque, deterministic id (`sha256(provider + path)`) instead of carrying the raw provider/path on the query string. The id is exposed to clients as the `proxy_id` field on `MediaItemImage` (injected during outbound serialization) and fetched at `/imageproxy/<image_id>?size=&fmt=`. The mapping is registered when the id is generated — write-through an in-process LRU in front of the cache controller, so resolving a freshly generated id never blocks on SQLite — and resolved back to `(provider, path)` when the endpoint serves the thumbnail. Because only server-registered ids resolve, the endpoint cannot be coerced into fetching an arbitrary URL.
- **Local-over-online.** Provider mappings are processed in priority order so local sources win over streaming/online ones, and online metadata is only fetched when enabled and (for most types) when an item actually needs a refresh. Online genres are not merged on top of locally-supplied ones when "prefer local genres" is set.
- **Refresh interval.** Enrichment for a given item only re-runs every `REFRESH_INTERVAL` (90 days) unless a refresh is forced, keeping load on the free online services low. Artist bios are re-derived each refresh and picked by a fixed preferred-language-first fallback policy.
- **Moving an artist to another MusicBrainz artist.** A stored MusicBrainz id is not looked up again, so a link moved on MusicBrainz would never reach the library. Refreshing an artist therefore checks the pages its stored MusicBrainz artist does not list: when they lead to another artist, the artist moves there and drops what came from the old one. It runs before Refresh reads a page, because a page of the old artist would bring its name and images back. Only a manual Refresh does this, so the background updates add no MusicBrainz requests.
- **Radio artwork.** Stations send free-form `artist - title` strings, so the radio subsystem normalizes and heuristically re-orders the names before matching them against the library and MusicBrainz, and caches both hits and misses to avoid hammering the providers.
- **Maintenance tasks.** The missing-metadata scan, playlist refresh and thumbnail-cache cleanup run daily at a per-instance randomized time so independent installations don't all hit the shared MusicBrainz mirror at once. Linking the library to MusicBrainz runs hourly instead: each run identifies a bounded batch of items with paced lookups.
- **The provider proxy's aggregate.** While the provider proxy is active, the MusicBrainz lookups of a link run read the proxy's aggregate of the item first (see the provider proxy README), so a settled answer costs the mirror nothing. An album of the library also takes the links of its release group's single official digital edition with the album's track count, after the release's own: a CD-tagged album then gets the streaming services the digital edition is linked to. Matching still decides every mapping as before; the aggregate only spares requests.
