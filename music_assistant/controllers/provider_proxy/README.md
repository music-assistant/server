# Provider proxy

Sends catalog and metadata requests of providers through the Music Assistant provider proxy: a caching proxy, run by the Open Home Foundation, that holds the app-level API keys of the providers. Each install signs in with its own key and spends points of its own budget on cache misses. Everything else goes to the provider directly as before, and so does a request that carries a user's own login, unless it is made on the provider's shared app (see below).

The proxy's side of the contract is its `docs/INTERFACE.md`.

## Switch

The controller is active when `PROXY_BASE_URL` in `constants.py` holds the address of the hosted proxy, or when the `MASS_PROVIDER_PROXY_URL` environment variable names one (for developers). There is no config entry: the address decides, and a change takes a restart.

While inactive, the shared http sessions get no middleware, no key is made, nothing is stored and no timer or request is started. `PROXY_BASE_URL` is empty, so for now the proxy is active only when a developer names one.

## Package layout

- `controller.py`: `ProviderProxyController`, reachable as `mass.provider_proxy`. Holds the middleware of the shared sessions, decides per answer of the proxy what happens, and keeps the circuit breakers, the budget wait, the counters and the diagnostics.
- `routes.py`: the routing table, the match of a request against it, and the rewrite of a request to the proxy.
- `client.py`: the install's account with the proxy: the stored key, its registration and the tokens.
- `identity.py`: the key itself and the assertions signed with it.
- `breaker.py`: the circuit breaker.
- `constants.py`: the switch, timeouts, waits and breaker settings.

## How a request goes through the proxy

`mass.http_session` and `mass.http_session_no_ssl` carry one aiohttp client middleware. It never changes the provider's request. For a request the table names, it sends a separate request to `<proxy>/v1/<route key><path>?<query>` through `mass.http_session` (so the proxy's certificate is always checked) and hands that response to the provider. Path and query keep their exact encoding, minus the app's key parameters (in any letter case); the request carries only the proxy token, `Accept` and `Accept-Language`, so a header the table forgot can never leak a key. To go directly instead, the middleware sends the provider's own request, credentials included.

A response that came through the proxy has the proxy's URL as `resp.url` and in `resp.request_info`, also in the error `raise_for_status` raises for it. The proxy token is taken out of those request headers once the answer arrives. A provider that reads either needs a look before its route is added.

A request goes through the proxy only when all of these hold:

- it is a `GET` without a body and without a `Range` header. A `HEAD` stays direct: some refusals of the proxy are told apart only by their body, which the answer to a `HEAD` lacks;
- its host (with the port when that is not the default) is one of the route's `hosts`, over http or https;
- its raw path lies below one of the route's `path_prefixes`; a prefix without a trailing slash matches at a segment boundary, as on the proxy. A route always names its paths, never a whole host: some providers serve audio on their API host;
- its raw path holds no encoded `%`, `/` or `\` (`%25`, `%2F`, `%5C`), as free text in the path, such as a name to search for, can. The proxy refuses the first, with the 404 that sends the whole route direct for an hour, and turns the others into a path separator;
- it carries none of the route's `user_credential_headers` or `user_credential_params`;
- it carries no `Authorization`, `Proxy-Authorization` or `Cookie` header and no query parameter with a common name for a user's login or signature (`access_token`, `token`, `sk`, `api_sig`, `password` and the others in `routes.py`), unless the route lists it as the app's key in `app_key_headers` or `app_key_params`, or as a login to the shared app in `shared_app_login_headers` (below). A user's token therefore never reaches the proxy.

Header and parameter names match in any letter case, as on the proxy.

Some providers answer catalog requests the same for every user of one app, even when the request carries the user's login: Spotify's Web API does for Music Assistant's own app. The proxy holds a key of that app, the shared app, so it can answer such a request without the login. The provider marks the requests it makes on the shared app with `on_shared_app()`, and the route names the login in `shared_app_login_headers`. A marked request goes to the proxy without the login, and only the direct call carries it. A request with that login that is not marked, such as one on a user's own app, stays direct.

## Routed providers

The routing table `ROUTES` in `routes.py` names these:

| Route | Requests | Stays direct |
| --- | --- | --- |
| `lrclib` | Lyrics lookups at `lrclib.net/api/get` | A lookup at a custom LRCLIB address, which is another host |
| `fanarttv` | Artist and album artwork at `webservice.fanart.tv/v3/music/`, without the app's `api-key`, which the proxy replaces by its own | A lookup with the user's own fanart.tv key (`client_key`) |
| `theaudiodb` | Artist, album and track lookups and name searches at `www.theaudiodb.com/api/v2/json/`, without the app's `X-API-KEY`, which the proxy replaces by its own | A name search for a name with a `%`, `/` or `\` in it |
| `applemusic` | Apple Music catalog requests at `api.music.apple.com/v1/catalog/`, without the app's developer token in `Authorization`, which the proxy replaces by its own | A request with the user's `Music-User-Token`, and everything outside the catalog: the account's library and stations under `/v1/me/`, stream assets, playback, licenses and the check of the developer token |
| `spotify` | Catalog requests of the shared client, Music Assistant's own Spotify app, at `api.spotify.com`: search, artists with their albums and top tracks, albums with their tracks, and tracks, without the user's login | Requests of a custom Client ID; the account's own data (`/v1/me`), playlists (the proxy's copy would hide a change to the user's own playlist), shows, episodes, audiobooks, browse and recommendations |

LRCLIB takes no key, so while the budget is used up a user's lyrics lookup goes directly. A fanart.tv, TheAudioDB or Apple Music lookup waits, as its direct call spends the app's key, and so does a Spotify request: its direct call carries the user's login, but spends the quota of Music Assistant's own app.

Apple Music sends a user's own developer token, entered during setup when the app's token is rejected, in the same header as the app's. The route cannot tell them apart, so the proxy replaces that token too, and while the budget is used up such a request waits as well.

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

A used-up budget is respected, not bypassed: going directly with a key all installs share would undo what the budget protects. The proxy's `Retry-After` starts a wait; a later 429 with a shorter one does not end it sooner. Background work (`RequestPriority.LOW`) gets `ProxyBudgetUsedUpError` with that wait, and during it is refused without a request. A user request still asks the proxy during the wait, because cache hits cost nothing; a 429 raises `ProxyBudgetUsedUpError` for it too, unless the route says its direct call spends no shared key (`direct_spends_shared_key=False`: no key, or the user's own), in which case it goes directly. The same holds when the proxy fails during the wait: a route whose direct call spends a shared key gets `ProxyBudgetUsedUpError` instead of the direct call.

The wait holds back only the requests the proxy would serve. `ProxyBudgetUsedUpError` is a `ResourceTemporarilyUnavailable` with the wait as its `backoff_time` and the message of a rate limit, but not a `RateLimited`: `throttle_with_retries` backs off or gives up on that one call and sets no cooldown, so the provider's throttler does not hold back its other calls.

Two kinds of circuit breaker stop asking the proxy while it fails, so no request pays a timeout first: one for the proxy as a whole and one per route. Each opens after three failures in a row, then lets one request try after a pause of a minute, which doubles with each failed try up to 15 minutes. A success closes it. Each request counts once, after its answer is known; requests that waited for the same failed token request count as one failure. Real requests drive them: the proxy's health endpoints are not public.

## Identity

The install's Ed25519 key is made when the first routed request needs a token, never while inactive or while no request is routed. It is stored in `settings.json` at `core/provider_proxy/identity`, next to the (empty) config values of the controller, with the key encrypted like other secrets in the settings:

```json
{"private_key": "_encrypted_...", "registered_with": "<proxy base URL>", "revoked_by": null}
```

A missing or unreadable block counts as no identity, so a new key is made. That costs a new registration and the proxy's lower budget for new keys, nothing more, which is why the block needs no migration.

- Registration happens once per key and proxy, a random part of ten minutes after the key is made, so a release does not register every install at once. Until then routed requests go directly. A failed registration is tried again after an hour (or the proxy's longer `Retry-After`) plus a random part of half an hour. There is never more than one registration scheduled or running, as the proxy allows only five an hour per address.
- The token lives in memory only and is renewed a minute before it expires; concurrent requests share one token request.
- `/token` answering "not registered" registers the same key again at once. "Not allowed" means the proxy revoked the key: that is stored, and requests go directly from then on, also after a restart, until another proxy address is used. Any other refusal pauses token requests for the proxy's `Retry-After`; without one for a minute after a 429 or 5xx, and for 15 minutes after anything else.

The controller logs neither the key, the token nor the proxy's address, and the diagnostics report holds none of them.

## Diagnostics

The `core.provider_proxy` section of the diagnostics report shows whether the proxy is active, whether the default address is used, whether the key is registered or revoked, whether a token is held, the breakers and the budget wait, and per route whether it is refused or not served and its counters: the `X-Cache` answers (`hit`, `miss`, `stale`), `budget_limited`, and `fallback_<reason>` for each request that went directly. The counters start over at each restart.
