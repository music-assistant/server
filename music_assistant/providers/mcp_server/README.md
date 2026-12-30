# MCP server

Serves a small, fixed set of tools to AI assistants through the Model Context Protocol, on the
`/mcp` endpoint of the webserver.

## Layout

| File | Holds |
|---|---|
| `__init__.py` | The provider: registers the routes and offers the endpoint to Home Assistant |
| `transport.py` | The streamable HTTP transport: one JSON-RPC message per POST, no sessions |
| `auth.py` | Who a request to `/mcp` runs as, and the address OAuth clients know the server by |
| `oauth.py` | The OAuth sign-in: metadata, registration, the consent page and the access token |
| `oauth_clients.py` | How OAuth clients are described, and the addresses they get answers at |
| `registry.py`, `tools.py` | The tools and how they are described to a client |
| `provider_tools.py` | The tools that other providers add |
| `helpers/resources/oauth_consent.html` | The consent page |

## Who a request runs as

Every request needs a bearer token. Two kinds work:

- a token for all of the server, such as the long-lived token a user makes in their profile or the
  one of the Home Assistant integration
- a token of the OAuth sign-in, which works on `/mcp` and nowhere else

The user of the token decides which tools are listed and which players and music they reach.

## The OAuth sign-in

An assistant on the internet signs its user in as described by the authorization part of the MCP
specification. The server is both the resource and the authorization server.

### Where it is available

Only on the External URL of the webserver, when that uses https and has no path. A request counts
as one to that address when its host (`X-Forwarded-Host`, else `Host`) is the one of the External
URL, port included. A reverse proxy therefore passes the host on. For any other request the routes
answer 404 and the 401 of `/mcp` has no `resource_metadata`, so that a client on the local network
keeps asking for a token. The setting is read for each request.

The origin of the External URL is the issuer, and `<issuer>/mcp` the resource.

| Route | Purpose |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` | The resource and its issuer (RFC 9728) |
| `GET /.well-known/oauth-authorization-server` | The endpoints and what they support (RFC 8414) |
| `POST /oauth/register` | Gives an app without a document a client ID (RFC 7591) |
| `GET /oauth/authorize` | Where the app sends the browser |
| `GET` and `POST /oauth/consent` | The consent page and the decision |
| `POST /oauth/token` | Trades the code for the access token |

### A sign-in

1. The app opens `/oauth/authorize` in the browser, with a PKCE challenge (S256). The server keeps
   the request, gives the browser a cookie and sends it to the
   [sign-in page](../../controllers/webserver/README.md#login-flow-standard) with a challenge of
   its own. Requests of one browser share the cookie, and each is only of use together with it.
2. The user signs in with any method the server has. The browser returns to `/oauth/consent` with a
   one-time code, which the server redeems for the user. No token is made for this step.
3. The server reads the description of the app, from its document or its client ID, and checks that
   the address in the request is one of its own. It keeps the user and the app with the request, so
   a reload shows the same page.
4. The consent page shows the name the app gives itself, the full address of its document if it has
   one, the full address its answer goes to with the host set apart, the user, and what the app
   gets. For an address on the computer of the user it asks whether the user started the app there.
5. The decision ends the request. The browser goes back to the app with a code or with
   `error=access_denied`, and with `state` and `iss` (RFC 9207).
6. The app trades the code at `/oauth/token`.

A guest or a service account can not give access, as those are no accounts of one person. This is
checked when the user signs in and again when the token is made.

Until step 3 it is not known whether the address in a request belongs to the app. Everything that
is wrong before that ends on a page of the server, never at that address.

### Apps

An app is known by a client ID metadata document or by a registration. Nothing about an app is
configured or stored.

With a document, the `client_id` is the https URL of a JSON document with the name and the redirect
addresses of the app. The document is read once per sign-in, after a user signed in who can give
access. The host has to be a name, not an address in any notation, that leads to a public address.
That is checked for the address that is connected to. Redirects are not followed, and time and size
are limited.

An app that has no document registers itself, and gets a `client_id` that holds its name and
addresses: `<record>.<signature>`. The signature is made with a key that is derived from the secret
of the access tokens for this purpose only, and covers the issuer. So the server recognizes its own
client IDs without a list of them, for as long as the secret and the External URL stay the same.
The answer says what the app is registered with. Addresses that can not be used are left out, and
without any address left the registration is refused. The size of the request, the name, the number
and length of the addresses and the length of the client ID are limited.

The name of a registered app is only what it says itself, and there is no document on a host that
belongs to it. The consent page says so, and leaves the address its answer goes to to judge it by.

Apps are public clients. PKCE ties a code to the app that asked for it, and what a document, a
registration or a token request says about keys or secrets plays no part.

A redirect address uses https, or http on a loopback address. It has to be in the description of
the app exactly as it is in the request. Only the port of an http address on loopback may differ, as
an app listens on any free one. The token request compares with the address of the sign-in, port
included.

### The token

A long-lived token (1 year, no refresh). Its name is the one the app gives itself with a host,
`<name> (<host>)`, so that apps with the same name can be told apart: the host of its document, or
for a registered app the one its answer went to. It holds the resource as a signed claim, which
`/mcp` names when it checks a token; see Authorization in the
[webserver README](../../controllers/webserver/README.md#authorization). It is in the list of tokens
in the profile of the user, who ends the access by removing it. It works on `/mcp` over every
address of the server. When the External URL changes the resource is another one, so the token stops
working. It stays in the list until the user removes it or it expires.

There is one scope, `mcp`. It is what an app gets, whatever it asks for.

### What is kept

Open requests (10 minutes) and codes (5 minutes, single use, stored as a hash) are kept in memory,
at most 100 of each. A restart or a reload of the provider ends them.
