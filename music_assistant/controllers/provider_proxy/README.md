# Provider proxy

Sends catalog and metadata requests of providers through the Music Assistant provider proxy: a caching proxy, run by the Open Home Foundation, that holds the app-level API keys of the providers. Each install signs in with its own key and spends points of its own budget on cache misses. Everything else goes to the provider directly as before, and so does a request that carries a user's own login, unless it is made on the provider's shared app (see below).

The proxy's side of the contract is its `docs/INTERFACE.md`.

## Switch

The controller is active when `PROXY_BASE_URL` in `constants.py` holds the address of the hosted proxy, or when the `MASS_PROVIDER_PROXY_URL` environment variable names one (for developers). `PROXY_BASE_URL` holds that address, so the proxy is active on every install, and the environment variable names another proxy in its place. There is no config entry: the address decides, and a change takes a restart.

The address is the proxy's issuer exactly as written, without a trailing slash or a path, because the install signs its token requests for that address.

While inactive, the shared http sessions get no middleware, no key is made, nothing is stored and no timer or request is started.

## Package layout

- `controller.py`: `ProviderProxyController`, reachable as `mass.provider_proxy`. Holds the middleware of the shared sessions and the proxy-only middlewares, decides per answer of the proxy what happens, and keeps the circuit breakers, the budget wait, the share of the budget background work may spend, the counters and the diagnostics.
- `routes.py`: the routing table with the proxy's miss cost of each route, the match of a request against it, and the rewrite of a request to the proxy.
- `aggregate.py`: the aggregate's evidence, the query built from it, and the answer read from the proxy.
- `client.py`: the install's account with the proxy: the stored key, its registration and the tokens.
- `identity.py`: the key itself and the assertions signed with it.
- `breaker.py`: the circuit breaker.
- `constants.py`: the switch, timeouts, waits, the budget share of background work and breaker settings.

## How a request goes through the proxy

`mass.http_session` and `mass.http_session_no_ssl` carry one aiohttp client middleware. It never changes the provider's request. For a request the table names, it sends a separate request to `<proxy>/v1/<route key><path>?<query>` through `mass.http_session` (so the proxy's certificate is always checked) and hands that response to the provider. A route with `subdomain_in_path`, for a provider with a host per language, puts the first label of the host before the path: `en.wikipedia.org/w/api.php` becomes `/v1/wikipedia/en/w/api.php`. Path and query keep their exact encoding, minus the app's key parameters (in any letter case); the request carries only the proxy token, `Accept` and `Accept-Language`, so a header the table forgot can never leak a key. To go directly instead, the middleware sends the provider's own request, credentials included.

A response that came through the proxy has the proxy's URL as `resp.url` and in `resp.request_info`, also in the error `raise_for_status` raises for it. The proxy token is taken out of those request headers once the answer arrives. A provider that reads either needs a look before its route is added.

A request goes through the proxy only when all of these hold:

- it is a `GET` without a body and without a `Range` header. A `HEAD` stays direct: some refusals of the proxy are told apart only by their body, which the answer to a `HEAD` lacks;
- its host (with the port when that is not the default) is one of the route's `hosts`, or a subdomain, on the default port, of one of its `subdomains_of` (for a provider whose host varies; the domain itself does not match), over http or https;
- its raw path lies below one of the route's `path_prefixes` and none of its `direct_paths`; a path without a trailing slash in either matches at a segment boundary, as on the proxy. A route always names its paths, never a whole host: some providers serve audio on their API host;
- its raw path holds no encoded `%`, `/` or `\` (`%25`, `%2F`, `%5C`), as free text in the path, such as a name to search for, can. The proxy refuses the first, with the 404 that sends the whole route direct for an hour, and turns the others into a path separator;
- it carries none of the route's `user_credential_headers` or `user_credential_params`;
- it carries no `Authorization`, `Proxy-Authorization` or `Cookie` header and no query parameter with a common name for a user's login or signature (`access_token`, `token`, `sk`, `api_sig`, `password` and the others in `routes.py`), unless the route lists it as the app's key in `app_key_headers` or `app_key_params`, or as a login to the shared app in `shared_app_login_headers` (below). A user's token therefore never reaches the proxy. A `Cookie` header does not count when it holds only Cloudflare's bot-management cookies (`__cf_bm`, `_cfuvid`, `cf_clearance`), which a provider behind Cloudflare, such as TuneIn, sets on every caller, and the cookies the route names in `non_login_cookies`, such as those archive.org sets on its error page for an item that is missing or unavailable at `/download/`, and those Wikimedia sets on every caller for its statistics and the caller's region. The shared sessions keep such cookies and send them back with every later request to the host. They carry no login, and the proxy never receives a cookie.

Header and parameter names match in any letter case, as on the proxy. Cookie names match exactly.

Some providers answer catalog requests the same for every user of one app, even when the request carries the user's login: Spotify's Web API and Tidal's official API do for Music Assistant's own app. The proxy holds a key of that app, the shared app, so it can answer such a request without the login. The provider marks the requests it makes on the shared app with `on_shared_app()`, and the route names the login in `shared_app_login_headers`. A marked request goes to the proxy without the login, and only the direct call carries it. A request with that login that is not marked, such as one on a user's own app, stays direct. Both providers answer per country, so they mark a request only once it names the account's country (Spotify's `market`, Tidal's `countryCode`): the proxy's token has no account to take it from.

## Routed providers

The routing table `ROUTES` in `routes.py` names these:

| Route | Requests | Stays direct |
| --- | --- | --- |
| `lrclib` | Lyrics lookups at `lrclib.net/api/get` | A lookup at a custom LRCLIB address, which is another host |
| `lastfm` | Last.fm recommendation lookups at `ws.audioscrobbler.com/2.0/` (charts, tag and country lists, similar artists and tracks, an artist's top tracks and tags), without the app's `api_key`, which the proxy replaces by its own | A lookup of a user's own listening data (with a `user` parameter), and the scrobbler, which signs its requests and sends them as `POST` |
| `fanarttv` | Artist and album artwork at `webservice.fanart.tv/v3/music/`, without the app's `api-key`, which the proxy replaces by its own | A lookup with the user's own fanart.tv key (`client-key`) |
| `theaudiodb` | Artist, album and track lookups and name searches at `www.theaudiodb.com/api/v2/json/`, without the app's `X-API-KEY`, which the proxy replaces by its own | A name search for a name with a `%`, `/` or `\` in it |
| `applemusic` | Apple Music catalog requests at `api.music.apple.com/v1/catalog/`, without the app's developer token in `Authorization`, which the proxy replaces by its own | A request with the user's `Music-User-Token`, and everything outside the catalog: the account's library and stations under `/v1/me/`, stream assets, playback, licenses and the check of the developer token |
| `archive` | Internet Archive searches at `archive.org/advancedsearch.php` and item metadata at `archive.org/metadata/` | The files themselves, audio included, at `/download/` and `/serve/` |
| `phishin` | Phish.in API requests at `phish.in/api/v2/`: shows, songs, tracks, tours, venues, years, tags, playlists and searches | The random show (`/api/v2/shows/random`), a different one on every call; the recordings themselves; and a search for a term with a `%`, `/` or `\` in it |
| `spotify` | Catalog requests of the shared client, Music Assistant's own Spotify app, at `api.spotify.com`: search, artists with their albums and top tracks, albums with their tracks, and tracks, without the user's login | Requests of a custom Client ID; the account's own data (`/v1/me`), playlists (the proxy's copy would hide a change to the user's own playlist), shows, episodes, audiobooks, browse and recommendations |
| `radiobrowser` | RadioBrowser's directory at the mirror the `radios` library picks under `api.radio-browser.info`: stats, stations and station searches, countries, languages and tags | The click counter (`/json/url/`), which counts each listener's address once a day, and the stations' streams |
| `tunein` | TuneIn searches at `opml.radiotime.com/Search.ashx` and station details at `/Describe.ashx` | The browse menus (`/Browse.ashx`), as TuneIn picks the local stations in them by the caller's address; a station's stream addresses (`/Tune.ashx`); and a request with a `username`, such as the user's favourites |
| `tidal` | Catalog requests at `openapi.tidal.com`: search, albums with their tracks, artists with their albums, top tracks and similar artists, tracks with their similar tracks, lyrics and credits, and the lookups by ISRC and barcode, without the user's login | The account's own collection (`/v2/userCollection...`) and its writes, and everything at `api.tidal.com` and `tidal.com`: the session, playlists, mixes, pages and playback |
| `wikipedia` | The lead of an artist's article at `/w/api.php` of the Wikipedia edition of a language, such as `en.wikipedia.org`, with exactly the query the Wikipedia provider sends: the proxy answers any other with its 404 | Everything else of Wikipedia, such as the articles themselves at `/wiki/` |
| `wikidata` | The Wikipedia titles of an entity at `www.wikidata.org/w/api.php`, with exactly the query the Wikipedia provider sends, as for `wikipedia` | Everything else of Wikidata |

LRCLIB, RadioBrowser, TuneIn, Internet Archive and Phish.in take no key, so while the budget is used up a user's request to them goes directly. A fanart.tv, TheAudioDB, Last.fm or Apple Music lookup waits, as its direct call spends the app's key, and so does a Spotify or Tidal request: its direct call carries the user's login, but spends the quota of Music Assistant's own app. A Wikipedia or Wikidata lookup waits too: it takes no key, but Wikimedia limits all installs together by the User-Agent they share.

Apple Music sends a user's own developer token, entered during setup when the app's token is rejected, in the same header as the app's, and Last.fm a user's own API key in the app's `api_key`. The route cannot tell them apart, so the proxy replaces that key too, the user's key serves only the direct call, and while the budget is used up such a request waits as well.

## Answers of the proxy

The proxy sets `X-Cache` on every answer that comes from the provider. Of its own answers only its 502 and 503 carry it.

| Answer | What happens |
| --- | --- |
| `X-Cache` present (`HIT`, `MISS`, `STALE`, also a relayed 3xx, 4xx or 5xx), other than a 502 or the proxy's own 503 | Handed to the provider as if it came directly |
| 404 without `X-Cache` | The proxy does not serve the route: direct, and the route goes direct for an hour |
| 400 without `X-Cache` | The request carries something the proxy refuses, a mistake in the table: direct, and the route goes direct until a restart (one warning) |
| 401, or a 400 naming the `authorization` header | A new token and one more try; refused again: direct, and counts towards the proxy's breaker |
| 429 without `X-Cache` | The install's budget is used up: see below |
| 502 with `X-Cache` | Direct; counts towards the route's breaker. The proxy answers a failure of its own key for the provider with the same 502 as a failure of the provider |
| 503 with `X-Cache` and the proxy's own body (`Not served; retry`) | Direct |
| 5xx without `X-Cache` | Direct; counts towards the proxy's breaker |
| Any other answer without `X-Cache` | Direct |
| No connection or a timeout | Direct; counts towards the proxy's breaker |

The proxy's timeout (`PROXY_TIMEOUT`) bounds how long a slow proxy delays the direct call. The caller's own timeout covers the request until the proxy's answer arrives; the body of that answer is read under `PROXY_TIMEOUT`, because aiohttp times a response by the request that made it.

A provider whose timeout covers both the proxy and the direct call needs one that leaves room for both: while the proxy is active, RadioBrowser passes the `radios` library 23 seconds, `PROXY_TIMEOUT` plus the library's own 8.

A used-up budget is respected, not bypassed: going directly with a key all installs share would undo what the budget protects. The proxy's `Retry-After` starts a wait; a later 429 with a shorter one does not end it sooner. Background work (`RequestPriority.LOW`) gets `ProxyBudgetUsedUpError` with that wait, and during it is refused without a request. A user request still asks the proxy during the wait, because cache hits cost nothing; a 429 raises `ProxyBudgetUsedUpError` for it too, unless the route says its direct call spends no shared limit (`direct_spends_shared_key=False`: no key or User-Agent limit all installs share, or the user's own key), in which case it goes directly. The same holds when the proxy fails during the wait: a route whose direct call spends a shared key gets `ProxyBudgetUsedUpError` instead of the direct call.

The wait holds back only the requests the proxy would serve. `ProxyBudgetUsedUpError` is a `ResourceTemporarilyUnavailable` with the wait as its `backoff_time` and the message of a rate limit, which names a wait of more than a minute, but not a `RateLimited`: `throttle_with_retries` backs off or gives up on that one call and sets no cooldown, so the provider's throttler does not hold back its other calls.

Background work may spend half of the budget, so it never uses up what user requests need: 30 points a minute (`BACKGROUND_POINTS_PER_MINUTE`, half the budget's 60) and, saved up for a burst, at most 150 points (`BACKGROUND_MAX_SAVED_POINTS`, half the proxy's reserve of 300). The controller keeps that share in memory as a bucket that starts full. Only a request that leads a fetch from the provider costs points, at the proxy's price for its route (`miss_cost` in the routing table). A background request takes that price from the bucket before it is sent, and gets it back when the proxy answered it from its cache (`X-Cache` `HIT`) or refused it before any fetch (a 400, 401, 404 or 429). A stale answer and a request that failed (a 5xx, a timeout) keep their points: the proxy charges a fetch it led whatever becomes of it, and also answers with a stale copy or an error after one that failed. When the bucket holds too little, the request is refused without asking the proxy, with `ProxyBudgetUsedUpError` and a wait until the bucket holds enough, at most 10 seconds for an established key and 40 for a new one; this starts no budget wait. `throttle_with_retries` sits that wait out before it tries again. A provider whose background lookup gets no retry (fanart.tv, TheAudioDB and Last.fm have none, LRCLIB gives background work a single attempt) wraps its request method with `wait_for_background_share`, which repeats a background call held back for at most `MAX_WAIT_TIME` until it answers: its lookup would otherwise fail, and leave the item without that provider's data until its next refresh. User requests are never held back or counted by the share. The price the share counts is the proxy's for the install's key: the miss cost times 4 in the first 24 hours after the key's registration, times 2 until 72 hours, then times 1, and times 1 from the start for a key registered before the end of the proxy's rollout (2027-02-01). These numbers mirror the proxy's and live in `constants.py` (`NEW_KEY_PRICE_STEPS`, `NEW_KEY_PRICE_EXEMPT_BEFORE`). The end of the rollout is a setting of the proxy's deployment: one that ends it earlier than the date here leaves the share counting too little for the keys registered in between, so the two dates change together. The registration time is the one the proxy answers the registration with, stored with the key; a key stored without one pays the established price.

A background aggregate takes 12 points at the key's price, the most one costs, and keeps one such point per answer it holds, as it does not say which of them it fetched, or all 12 when it failed. A refused aggregate costs nothing, as MA then looks the item up itself, while a refused lookup of another route fails. So an aggregate takes points only while the bucket keeps 120 of them for the other lookups afterwards (`BACKGROUND_POINTS_KEPT_FROM_AGGREGATES`, one minute's refill short of the full bucket), or, at the 4x price of a key's first 24 hours, which leaves fewer, only from a full bucket; held back, it is no answer, as during the budget wait.

Two kinds of circuit breaker stop asking the proxy while it fails, so no request pays a timeout first: one for the proxy as a whole and one per route. Each opens after three failures in a row, then lets one request try after a pause of a minute, which doubles with each failed try up to 15 minutes. A success closes it. Each request counts once, after its answer is known; requests that waited for the same failed token request count as one failure. Real requests drive them: the proxy's health endpoints are not public.

## Requests only the proxy may answer

A provider that paces its requests with a throttler takes a slot before it sends one, so the middleware of the shared sessions decides between proxy and direct only after that wait: a request the proxy answers waits as long as one that goes directly. `proxy_only_middlewares` lets such a provider skip the wait for the requests the proxy answers, without opening a way to the provider that skips it.

A request that carries them as its own middlewares (a request's `middlewares=` replaces the session's in aiohttp) returns the provider's answer through the proxy, or raises `ProxyUnavailableError` and is never sent to the provider: not while the proxy is inactive, not when no route matches, not on a redirect. During a used-up budget it raises `ProxyBudgetUsedUpError` instead when the route's direct call spends a shared key, as the middleware of the shared sessions would. After `ProxyUnavailableError` the provider sends the request the usual way: it waits for its slot, and the middleware of the shared sessions proxies it or sends it directly within that slot. After `ProxyBudgetUsedUpError` each provider decides for itself: it sends the request the usual way as well, where the middleware applies the used-up budget as it does for any request, or it gives up on the request. The try counts no fallback; the usual way counts its own.

The pacing cannot move into the middleware of the shared sessions. aiohttp starts a request's timeout before it runs the middlewares, so a slot taken there would be waited for within the caller's timeout, and a throttler that refuses from within the request would look like the provider's own rate limit to the retry helper.

While the proxy is active, Spotify's shared client makes the try for user actions and playback. Its background work keeps its slot, so it never spends the budget faster than its pace, and a used-up budget never holds back the user's requests because of it. fanart.tv makes the try for every lookup, background work included: the share of background work already paces that, and a used-up budget or share raises `ProxyBudgetUsedUpError` to `wait_for_background_share` or the user, never a direct call. A lookup with the user's own fanart.tv key matches no route, so it takes its slot as before. RadioBrowser makes no such try: the `radios` library sends its requests itself, so each of its lookups waits for its slot, also one the proxy answers from its cache.

## The aggregate of an item

Besides relaying single requests, the proxy answers `GET /v1/aggregate/{artist|album|track}` with the MusicBrainz mirror's answers for one item: the proxy runs MA's own lookup order against the mirror, through its cache, and returns each answer unchanged under the request MA would have made. `ProviderProxyController.aggregate` asks for it; the MusicBrainz provider uses it.

- The query holds the item's evidence (`AggregateEvidence`): its MusicBrainz id, up to three service URLs, and the barcodes and release group of an album or the ISRCs of a track, in the order MA's own lookup uses them, plus the domains of the install's streaming providers. A value MA can tell the proxy would refuse, such as a malformed barcode, is left out; a query the proxy refuses anyway costs only that item its aggregate. Background work adds `priority=low`, a forced refresh `refresh=1`.
- An album also gets the first page of its release group's releases, which MA's "single official digital edition" rule reads. An album opened by its MusicBrainz release id asks without that page (`listing=0`), as that open reads only the release.
- The MusicBrainz client asks for the aggregate lazily, on the first request within a lookup that MA's own cache does not answer and that the aggregate is built from: a lookup of the item's evidence (a URL, an album's barcode or release group, a track's ISRC) or the details of its own MusicBrainz id. MA's other requests, such as a name search, never ask for it. The client serves every request the aggregate holds from it, through `@use_cache` and without a throttler slot (`MusicBrainzAPIClient.aggregate_scope`). A request it lacks goes to the mirror as before, except in the two playback fallbacks: they only take what the aggregate and MA's own cache hold, so a user's wait never gains a mirror request. MA's checks decide every mapping as they did; the aggregate only spares requests. Its summary per service is only logged.
- While the proxy is inactive, no aggregate is asked for and every lookup runs as before.

| Answer | What happens |
| --- | --- |
| 200, a version 1 aggregate of the kind asked | Used; a `retry_after` in it starts or extends the budget wait as a 429 does |
| 200 that can not be read | MA looks the item up itself (`fallback_invalid`), with one warning until a restart |
| 400 | MA looks the item up itself (`fallback_refused`): usually one item with a value the proxy does not take. Ten in a row (`AGGREGATE_REFUSALS_TO_STOP`), without a 200 between them, are a bug on one side: MA then looks items up itself until a restart (one warning) |
| 401, or a 400 naming the `authorization` header | A new token and one more try; refused again: MA looks the item up itself, and it counts towards the aggregate's breaker |
| 404 | The proxy does not serve aggregates: MA looks items up itself for an hour |
| 429 | As for any request above; MA looks the item up itself |
| 5xx, no connection, a timeout | MA looks the item up itself; counts towards the aggregate's breaker |

The aggregate keeps its state under the route key `aggregate`, a route of its own that no provider request matches: refused, not served, its breaker and its counters. Its failures count only towards its own breaker, never towards the proxy's: an aggregate that times out says nothing of the provider routes. Its timeout (`AGGREGATE_TIMEOUT`, 8 seconds) is the proxy's five second deadline plus the trip and a body of a few hundred KB.

## Identity

The install's Ed25519 key is made when the first routed request needs a token, never while inactive or while no request is routed. It is stored in `settings.json` at `core/provider_proxy/identity`, next to the (empty) config values of the controller, with the key encrypted like other secrets in the settings:

```json
{"private_key": "_encrypted_...", "registered_with": "<proxy base URL>", "revoked_by": null, "registered_at": 1801612800}
```

A missing or unreadable block counts as no identity, so a new key is made. That costs a new registration and the proxy's lower budget for new keys, nothing more, which is why the block needs no migration.

- Registration happens once per key and proxy, a random part of ten minutes after the key is made, so a release does not register every install at once. Until then routed requests go directly. A failed registration is tried again after an hour (or the proxy's longer `Retry-After`) plus a random part of half an hour. There is never more than one registration scheduled or running, as the proxy allows only five an hour per address.
- A registration the proxy accepts stores when the proxy registered the key (`client_id_issued_at` of its answer) as `registered_at`, the time the price of a new key counts from; each new registration replaces it, and an answer without a usable time leaves it unknown.
- The token lives in memory only and is renewed a minute before it expires; concurrent requests share one token request.
- A `/token` refusal is read by its `reason` field, not by its text. `not_registered` registers the same key again at once. `revoked` means the proxy revoked the key: that is stored, and requests go directly from then on, also after a restart, until another proxy address is used. Any other refusal pauses token requests for the proxy's `Retry-After`; without one for a minute after a 429 or 5xx, and for 15 minutes after anything else.

The controller logs neither the key, the token nor the proxy's address, and the diagnostics report holds none of them.

## Diagnostics

The `core.provider_proxy` section of the diagnostics report shows whether the proxy is active, whether the default address is used, whether the key is registered or revoked, whether a token is held, the price multiplier of the key, the breakers, the budget wait and the points left of the share of background work, and per route whether it is refused or not served and its counters: the `X-Cache` answers (`hit`, `miss`, `stale`), `budget_limited`, `background_share_limited` for each background request the share held back, and `fallback_<reason>` for each request that went directly. The `aggregate` section shows the same for the aggregate, counting `complete` and `incomplete` answers instead of `X-Cache` answers. The counters start over at each restart.
