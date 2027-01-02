# Webserver and Authentication Architecture

This document provides a comprehensive overview of the Music Assistant webserver architecture, authentication system, and remote access capabilities.

## Table of Contents

- [Overview](#overview)
- [Core Components](#core-components)
- [Authentication System](#authentication-system)
- [Remote Access (WebRTC)](#remote-access-webrtc)
- [Request Flow](#request-flow)
- [Security Considerations](#security-considerations)
- [Development Guide](#development-guide)

## Overview

The Music Assistant webserver is a core controller that provides:
- WebSocket-based real-time API for bidirectional communication
- HTTP/JSON-RPC API for simple request-response interactions
- User authentication and authorization system
- Frontend hosting (Vue-based PWA)
- Remote access via WebRTC for external connectivity
- Home Assistant integration via Ingress

The webserver runs on port `8095` by default and can be configured via the webserver controller settings.

## Core Components

### 1. WebserverController ([controller.py](controller.py))

The main orchestrator that manages:
- HTTP server setup and lifecycle
- Route registration (static files, API endpoints, auth endpoints)
- WebSocket client management
- Authentication manager initialization
- Remote access manager initialization
- Home Assistant Supervisor announcement (when running as add-on)

**Key responsibilities:**
- Serves the frontend application (PWA)
- Hosts the WebSocket API endpoint (`/ws`)
- Provides HTTP/JSON-RPC API endpoint (`/api`)
- Manages authentication routes (`/login`, `/auth/*`, `/setup`)
- Serves API documentation (`/api-docs`)
- Handles image proxy and audio preview endpoints

### 2. AuthenticationManager ([auth.py](auth.py))

Handles all authentication and user management:

**Database Schema:**
- `users` - User accounts, each holding the id of a (builtin or custom) role and an optional
  email address, which is stored stripped and lower-cased and is unique when set
- `roles` - Custom user roles (the builtin roles are defined in code and never stored)
- `user_auth_providers` - Links users to the built-in sign-in and to Home Assistant accounts
  (many-to-many)
- `user_identities` - The identities at identity providers that sign a user in, each unique by
  issuer and subject, with the profile the identity provider last gave for it
- `webauthn_credentials` - The passkeys of users, each with the host name it works on, its public key
  and its name
- `auth_tokens` - Access tokens with expiration tracking
- `join_codes` - Short codes (QR code or link sign-in) that are exchanged for an access token
- `settings` - Schema version and configuration

**Authentication Providers:**
- **Built-in Provider** - Username/password authentication with PBKDF2-HMAC-SHA256 hashing
- **Auth providers** - Providers of type `auth` that sign users in elsewhere with a redirect: Home
  Assistant (`hass_auth`, built in, loaded with the `hass` provider) and OpenID Connect (`oidc`,
  one instance per identity provider)

**Token Types:**
- **Short-lived tokens**: Auto-renewing on use, 30-day sliding expiration window capped at 90 days from creation (for user sessions)
- **Guest tokens**: Short-lived tokens of guest users get a fixed 1-day expiration instead, without renewal
- **Long-lived tokens**: No auto-renewal, 1-year expiration (for integrations/API access)

Tokens are HS256-signed JWTs ([helpers/jwt_auth.py](../../helpers/jwt_auth.py)), each backed by
a row in `auth_tokens`. The JWT's `exp` holds the token's hard limit (the fixed expiry of guest
and long-lived tokens, the 90-day cap of short-lived ones); the row adds the sliding expiration
and revocation. Older non-JWT tokens are still accepted through their hash.

**Security Features:**
- Rate limiting on login attempts and password changes (progressive delays)
- Password hashing with PBKDF2-HMAC-SHA256 (100,000 iterations) and user- and server specific salts
- Tokens signed with a random per-server secret
- WebSocket disconnect on token revocation
- Session management and cleanup

**User Roles:**

A role is a named set of scopes. The builtin roles are defined in code (`ROLE_SCOPES` in
[helpers/auth_middleware.py](helpers/auth_middleware.py)) and can not be changed:
- `ADMIN` - Full access to all commands and settings
- `USER` - Standard access, including adding and managing their own music sources
- `GUEST` - Read-only access, without player or queue control (used for the join-code
  sessions of the party plugin, the music quiz and cast dashboards; the party and quiz
  commands a guest may run check guest access themselves). A guest's browser player plays and
  shows what is playing, but its Sendspin connection is forwarded without the controls that its
  account may not use.
- `SERVICE` - Standard access plus player config, reading user accounts and impersonation,
  but no music sources of its own (used by the Home Assistant integration)

Admins can add custom roles (`auth/role/create`, `auth/role/update`, `auth/role/delete`),
which are stored in the `roles` table and kept in memory for the scope checks. A custom role
is a household member: it always holds the read scopes of a guest plus player and queue
control, and the scopes its granted scopes are of no use without. The scopes that reach
into accounts, the private things of other members or the server itself (`users.manage`,
`users.impersonate`, `library.manage`, `config.providers.write`, `config.core.write` and
`system.manage`) stay with the builtin admin role. The live sessions of a user, and the
Sendspin connections forwarded for it, are closed when its role, or the scopes of its custom
role, change, so its clients reconnect with the new scopes. The last enabled admin can not
lose the admin role, be disabled or be deleted.

### 3. RemoteAccessManager ([remote_access/](remote_access/))

Manages WebRTC-based remote access for external connectivity:

**Architecture:**
- **Signaling Server**: Cloud-based WebSocket server for WebRTC signaling (hosted at `wss://signaling.music-assistant.io/ws`)
- **WebRTC Gateway**: Local component that bridges WebRTC data channels to the WebSocket API
- **Remote ID**: Unique identifier (26 letters and digits) for connecting to specific instances

**How it works:**
1. Remote access can be enabled regardless of Home Assistant Link subscription
2. A unique Remote ID is derived from the WebRTC certificate of the instance
3. The gateway connects to the signaling server and registers with the Remote ID
4. Remote clients (PWA or mobile apps) connect via WebRTC using the Remote ID
5. Data channel messages are bridged to/from the local WebSocket API

**Connection Modes:**

- **Basic Mode** (default, no HA Link required):
  - Uses public STUN servers (Home Assistant, Google, Cloudflare)
  - Works in most network configurations
  - May not work behind complex NAT setups or corporate firewalls
  - Free for all users

- **Optimized Mode** (with HA Link subscription):
  - Uses Home Assistant Link STUN/TURN servers
  - Reliable connections in all network configurations
  - TURN relay servers ensure connectivity even in restrictive networks
  - Requires active Home Assistant Link subscription

**Key features:**
- Automatic reconnection on signaling server disconnect
- Multiple concurrent WebRTC sessions supported
- No port forwarding required
- End-to-end encryption via WebRTC (DTLS-SRTP)
- Automatic mode switching when HA Link status changes

### 4. WebSocket Client Handler ([websocket_client.py](websocket_client.py))

Manages individual WebSocket connections:
- Authentication enforcement (Ingress connections are signed in from the HA headers; on others
  only public commands run before a successful `auth` command)
- Command routing and response handling
- Event subscription and broadcasting
- Connection lifecycle management
- Token validation and user context

### 5. Authentication Helpers

**Helpers ([helpers/auth_middleware.py](helpers/auth_middleware.py)):**
- Request authentication for HTTP endpoints, called per handler (there is no aiohttp middleware)
- User context management (contextvars)
- Ingress detection (Home Assistant add-on)
- Token extraction from Authorization header

**Providers ([helpers/auth_providers.py](helpers/auth_providers.py)):**
- Base classes for authentication providers
- Built-in username/password provider
- Account lookup and linking for a Home Assistant sign-in (the sign-in itself is the
  `hass_auth` provider)
- The picture of a Home Assistant user: read once from the connected Home Assistant, in the
  background, and kept in `avatar_url` as the data URL of a small JPEG, so it loads wherever Music
  Assistant does. A picture the user already has stays; clearing it reads the current one again
- Rate limiting implementation

**Identities ([identities.py](identities.py)):**
- What is stored of the external identities linked to a user (`StoredIdentity`)
- `IdentityManager`, which the authentication manager holds as `identities`: links an identity to
  a user, lists and unlinks those of a user, and finds, links or creates the user of a sign-in. It
  works on the users and the database of the authentication manager, which keeps the schema and
  the rules for usernames, email addresses and roles

**Sign-in policy ([sign_in_policy.py](sign_in_policy.py)):**
- `SignInPolicyManager`, which the authentication manager holds as `policy`: the two settings of
  the sign-in policy, the rule for switching passwords off and what is in force right now (see
  [The Sign-in Policy](#the-sign-in-policy))

**Passkeys ([passkeys.py](passkeys.py)):**
- `PasskeyManager`, which the authentication manager holds as `passkeys`: where passkeys work, the
  browser prompts that are open, adding, listing, renaming and removing the passkeys of a user, and
  finding the user a passkey signs in
  (see [Passkeys](#passkeys))

**Sign-ins of devices ([device_sign_in.py](device_sign_in.py)):**
- `DeviceSignInManager`, which the authentication manager holds as `device_sign_ins`: the sign-ins
  that devices started, the user who decides on one and the outcome for the device
  (see [Signing In a Device](#signing-in-a-device))

**Sign-in flow ([helpers/login_flow.py](helpers/login_flow.py)):**
- Pending sign-ins (`PendingLoginStore`): 10 minutes each, single use, at most 100 at once.
  Each has a purpose: `login`, `link` or `test`
- One-time codes of verified sign-ins (`AuthorizationCodeStore`): 5 minutes each, single use, at
  most 100 at once, stored hashed
- What an auth provider returns: the verified identity (`ExternalIdentity`) or the reason the
  sign-in fails (`LoginFlowError`)
- What a sign-in test needs of an identity provider (`SignInAuthorizer`) and gives to the setup
  flow that started it (`SignInTest`)
- How a client reaches the server (`AuthTransport`: direct, Remote Access or Ingress)
- PKCE S256 verification of client code verifiers

**Audio websocket handshake ([helpers/ws_handshake.py](helpers/ws_handshake.py)):**
- Login of the websocket routes that are not part of the websocket API: live announcements and
  the microphone of a room correction session, which a client streams audio to, and the
  [visualizer](../streams/visualizer/README.md)
- Ingress connections are signed in from the HA headers, others send an `auth` message with
  their token first, and the user needs the scope the route asks for
- Reads the first messages with a timeout, and closes a rejected connection with the reason
- A route that checks the access of its user only at the sign-in holds
  `WebserverController.route_connection()` while the client is connected. That closes the
  connection when the token is revoked, the user is disabled or gets another role, or the players
  the user may use change. The visualizer does

## Authentication System

### First-Time Setup Flow

1. **Initial State**: No users exist
2. **Setup Required**: User is redirected to `/setup`, which serves the frontend; the query string
   travels along so a client's `return_url` and `device_name` survive a reload
3. **Admin Creation**: The frontend opens its setup wizard on the "Create your account" step,
   which posts username, password and display name to `POST /setup`; the server creates the
   first admin and answers with a token (or, for a trusted `return_url`, where to hand it back)
4. **Onboarding wizard** The frontend signs in with the token and continues the wizard on the
   same page; `POST /setup` answers 409 from then on
5. **Onboarding Complete**: User completes onboarding and the `onboard_done` flag is set to `true`

### First-Time Setup Flow when HA Ingress is used

1. **Initial State**: No users exist
2. **Auto user creation**: User is auto created based on HA user
4. **Setup completes** User gets redirected to the frontend
5. **Onboarding wizard** The frontend shows the onboarding wizard if it detects 'onboard_done' is False
4. **Onboarding Complete**: User completes onboarding and the `onboard_done` flag is set to `true`

### Login Flow (Standard)

1. **Client Request**: POST to `/auth/login` with credentials
2. **Provider Authentication**: Credentials validated by authentication provider
3. **Token Generation**: Short-lived token created for the user
4. **Response**: Token and user info returned to frontend
5. **Subsequent Requests**: Token included in Authorization header or WebSocket auth command

A client that is not the web app opens the sign-in page of the server,
`/login?return_url=<its callback>` ([login.html](../../helpers/resources/login.html)), which posts
the `return_url` along with the credentials. Once these are verified, the address decides (see
`is_allowed_redirect_url` in [redirect_validation.py](../../helpers/redirect_validation.py)):

- **Trusted**: the answer also holds `redirect_to`, the `return_url` with the token added as `code`
- **Valid but not trusted**: the answer is `success` with `confirm_return_url: true`, and no token is
  made. The page then asks the question of the redirect sign-in below
  ([sign_in_consent_card.html](../../helpers/resources/sign_in_consent_card.html)). Continue posts
  the credentials again with `return_url_confirmed: true`, which is answered as for a trusted
  address. Cancel returns to the `return_url` with `error=access_denied` and `error_description`.
  A page that can ask this is never shown in a frame
- **Invalid**: the login is refused (HTTP 400) and no token is made

A client that adds a PKCE `code_challenge` with `code_challenge_method=S256` to the address of the
page gets a [one-time code](#login-flow-redirect-sign-in-with-a-one-time-code) at its `return_url`
instead of a token, whichever sign-in method the user picks. The page passes both on to
`/auth/login` and `/auth/authorize`, which refuse any other challenge and one without a
`return_url` (HTTP 400). The rules above decide about the address in the same way, but `redirect_to`
then holds the code and the `state` of the sign-in, and the answer holds no `token` or `user`. While
the server has no user yet, `/login` leads to the setup without the `return_url` of such a client,
as the setup hands back a token.

Without a `return_url` no client waits for the sign-in, so `/login` sends the browser on to the web
app with its query kept: the web app has its own sign-in page and reads a join code itself.

### Login Flow (Home Assistant OAuth)

1. **Initiate OAuth**: GET `/auth/authorize?provider_id=homeassistant&return_url=...` (or the
   `auth/authorization_url` command) starts a pending sign-in and answers with the Home Assistant
   `authorization_url` (the command also returns its `state` and `expires_at`). A start while 100
   sign-ins are pending is refused (HTTP 429 on the HTTP route). A provider that can not start
   the sign-in gives its reason: the `error` of the command (with its `translation_key`), the text
   of a 400 on the HTTP route
2. **Authorize in HA**: The client opens that URL and the user signs in to Home Assistant. When
   the sign-in returns to the External URL, Home Assistant opens on its external or Cloud URL when
   that is public. The server sends its own PKCE pair to Home Assistant on every sign-in, and uses
   the origin of the callback URL as `client_id`
3. **OAuth Callback**: HA redirects back to `/auth/callback` with code and state. This one path
   serves every provider: the pending sign-in that `state` names tells which one, and a
   `provider_id` query is ignored. The callback is on the External URL when the sign-in started
   there or over Remote Access (judged by the return URL, or for a native app by how its websocket
   connection came in), else on the base URL. It is never on another address the client used, as
   an identity provider only accepts the callback URLs registered with it
   (`WebserverController.get_auth_callback_base`). Over Ingress, where the user is already signed
   in, a redirect sign-in is refused. For a provider that only returns to an https address
   (`AuthProvider.requires_https_callback`) the callback is always on the External URL, and the
   sign-in is refused (`https_external_url_required`) when that is not https
4. **Token Exchange**: Code exchanged for HA access token. The server exchanges the code itself;
   as add-on it reaches Home Assistant on its internal URL first, then the external and cloud URL
5. **User Lookup/Creation**: The user linked to the HA account is used. Otherwise the HA account
   is linked to the MA user with the same username, or a new user is created (unless the
   `create_users` option of `hass_auth` is off). Linking by username is refused for a service
   account or the reserved system account, for an account already linked to another external
   account or to an identity at an identity provider, and for an administrator when the HA user is
   not one or its role can not be read. A refused link fails the sign-in and creates no second
   account. An HA user with the reserved system username gets no account
6. **Token Generation**: For a client that sent no `code_challenge` (one that did gets a one-time
   code after step 3, see below), a short-lived MA token is created and the callback answers with
   [oauth_callback.html](../../helpers/resources/oauth_callback.html), which carries the token and
   the `return_url` with the token appended as `code` parameter
7. **Client Handling**: The page asks first when `return_url` is valid but not trusted, with the
   question of the one-time code flow below (its step 2). Trusted are the same origin, localhost,
   the configured base URL and External URL, `my.home-assistant.io` and the app URLs (see
   `is_allowed_redirect_url` in [redirect_validation.py](../../helpers/redirect_validation.py)).
   A popup whose `return_url` is an absolute URL on the server's own origin posts the token to
   its opener (an `oauth_success` message) and closes; otherwise the page navigates to
   `return_url` (`/` when none or an invalid one was given), where the client reads the token
   from the `code` parameter
8. **Failure**: The callback answers with [error.html](../../helpers/resources/error.html), which
   gives the reason and a way back: to the sign-in page (`/login`) with the same `return_url` when
   the sign-in was started there without a `code_challenge` (its `return_url` is then the callback
   of a client), else to the `return_url`, or to the start page of the server when the sign-in is
   not known (any more) or has no valid `return_url`

### Login Flow (redirect sign-in with a one-time code)

A client on a direct connection that sends a PKCE challenge gets a one-time code at its return URL
and trades it for its token. This works for every auth provider.

A [passkey](#passkeys) goes through it too, with a page of the server itself in the place of the
identity provider.

1. **Start**: The client calls `auth/authorization_url` with a `return_url`, a `code_challenge` and
   `code_challenge_method: "S256"`, and keeps the `state` of the answer with its code verifier. The
   return URL is required, as that is where the code goes. A client can also open the
   [sign-in page of the server](#login-flow-standard) with the same `return_url` and challenge; it
   learns the `state` when the browser returns. With a password there is no callback: the server
   verified the user itself, so the code holds that user
2. **Callback**: `/auth/callback` lets the provider verify who signed in and keeps that identity
   with the sign-in under a one-time code (`AuthorizationCodeStore`). No user is looked up, created
   or linked and no token is made. The browser goes to the `return_url` with `code` and `state`
   added to its query: with a redirect when that URL is trusted, else from a page that names its
   origin and asks first
   ([sign_in_consent.html](../../helpers/resources/sign_in_consent.html)). An address stops being
   asked about once it is set as the External URL, which the page says for an address that setting
   accepts. Cancel on that page returns to the `return_url` with `error=access_denied`,
   `error_description` and `state`, and leaves the code to expire. The page is never shown in a
   frame. A sign-in to link is only redirected to this server itself (the address of the callback,
   the base URL or the External URL) or to the mobile app, and asks first for any other address
3. **Failure**: When the identity provider returns an error or the sign-in can not be verified, a
   trusted `return_url` gets `error` (a translation key), `error_description` (the reason in
   English) and `state` instead. For any other the callback answers with its error page,
   whose button names the origin of the `return_url` and leads there without them
4. **Exchange**: The client calls `auth/exchange(state, code, code_verifier)`. Any attempt that
   is not throttled uses the code up. An unknown or expired code, another state and a wrong
   verifier all fail with `sign_in_expired`. The provider then resolves the user of the identity,
   so an account is found, linked or created only for the client that started the sign-in. The
   answer and the throttling are those of the remote app below. Code inside the server that started
   the sign-in calls `redeem_sign_in_code` instead, which returns the user and makes no token. The
   [MCP server](../../providers/mcp_server/README.md) signs in the users of its OAuth clients this way

The server adds its parameters to the query of the `return_url` as it was given, so a client
keeps `code`, `state` and `error` out of it. A client that sends no challenge gets the token as
described above.

### Login Flow (remote app)

The remote app (app.music-assistant.io, or the mobile app over Remote Access) can sign in with
Home Assistant or an identity provider without an External URL. The login token never travels in
a URL on this path.

1. **Initiate OAuth**: Over its Remote Access connection the client calls
   `auth/authorization_url` with `redirect_target: "app"`, a PKCE `code_challenge` and
   `code_challenge_method: "S256"`. This is only allowed when the connection really comes from the
   Remote Access gateway (it is the connection the gateway opened for the live session that its
   `webrtc_session_id` names) and when the provider lists `supports_remote_app` in
   `auth/providers`, because the user's browser must reach it from anywhere. For Home Assistant
   that is when it reports an external or Home Assistant Cloud URL, or the configured `hass` URL
   is public; for an OpenID Connect provider when its issuer is on a public address. A
   [passkey](#passkeys) has rules of its own and a page of the remote app in the place of the
   identity provider
2. **Authorize**: The callback is `https://app.music-assistant.io/auth/callback/`. For Home
   Assistant the `client_id` is `https://app.music-assistant.io`
3. **Callback page**: The identity provider redirects to that page, which hands `code` and
   `state` to the app window or, for an `n.` state (a `musicassistant://` return URL), to the
   mobile app. The page for a passkey returns to the mobile app itself
4. **Exchange**: The client calls `auth/exchange(state, code, code_verifier)` over its remote
   connection. The server takes the pending sign-in (single use), checks the verifier against the
   challenge, exchanges the code with the identity provider using its own PKCE verifier,
   resolves the user like the regular flow (creating users and refusing disabled ones included) and
   answers like `auth/login`. For a passkey it verifies the code itself. Failed exchanges are
   throttled per connection

A client that sends no challenge keeps the regular flow, including the External URL callback
over Remote Access.

### The User of a Sign-in at an Identity Provider

An auth provider verifies who signed in and returns an `ExternalIdentity`: the issuer and subject
of the account, with the profile the identity provider gave. `AuthProvider.resolve_user` decides
which user that is. Its default is `IdentityManager.resolve_federated_user`, which takes the
first of these that applies:

1. **Linked identity**: the user that `user_identities` links the issuer and subject to is signed
   in, and the stored profile of the identity is refreshed. The profile of the user is not
   rewritten by a sign-in
2. **Verified email address**: the identity is linked to the user whose email address is the one
   the identity provider gave as verified (`email_verified`). An address that is not verified, and
   a username, never link. A user is linked this way to one identity per issuer: when the user
   already has another identity of the same issuer, the sign-in is refused with
   `login_email_linked_elsewhere` and the log names the user. An administrator is never linked by
   email address: the sign-in is refused with `login_admin_not_linked` until the administrator
   linked it, in the profile of the web app or with the test in the setup flow of the provider
3. **New user**: when the provider creates users (`AuthProvider.provisioning`), a user is created
   and linked. Its username is the one of the identity, else the part of the email address before
   the `@`, else `user`; a name that is taken gets `-2` to `-9`, then a random suffix. Its role is
   that of the first group in the role mapping of the provider that the identity is in, else the
   default role of the provider. The email address is stored when it is verified and no other user
   holds it. The role mapping counts when the user is created, not at later sign-ins
4. **Refused**: any other sign-in fails with `login_no_account`

What holds for every step:

- A disabled user is refused (`user_account_disabled`), also when only its email address matches:
  no second account is created for it
- A guest and a service account are never linked and never found by their email address, and
  neither role can be given to a new user. A guest account is shared and signs in with a join
  code; the service account belongs to the Home Assistant integration
- A role that does not exist (any more), or is one of those two, creates no user: the sign-in
  fails with `login_role_unavailable` and the log names the role
- Looking up, linking and creating run under one lock, so two sign-ins of one new identity create
  one user
- An identity whose user was deleted is linked again as if it were new

The email address of a user is set by an administrator (`auth/user/create` and `auth/user/update`
take `email`, which needs the `users.manage` scope). It is returned with the user: to the user
itself (`auth/me`) and to a caller with the `users.read` scope (`auth/user`, `auth/users`). Other
members only get a `UserSummary`, which has no email address.

**Users without a password.** A user has a password when it has a `builtin` row in
`user_auth_providers`; `User.has_password` tells clients so, wherever a user is returned.
`auth/user/create` without a `password` creates a user without that row, who signs in at an identity
provider only:

- It needs an email address (`email_or_password_required`): the first sign-in for which an identity
  provider verified that address is linked to the user (step 2 above), later ones find the identity
- An administrator, a guest and a service account are never found by their email address, so none
  of them is created without a password (`role_requires_password`). A role change follows the same
  rule: a user gets one of these roles only when it has a password, a usable passkey or a linked
  identity whose auth provider is loaded
- The user can set a password later, and an administrator can set one for it (`auth/user/update`)

`User.login_methods` lists the ways a user can sign in: `password`, then `passkey` when it has a
usable [passkey](#passkeys), then for each linked identity whose auth provider is loaded, by the
same rule as the last way in below, the id a client starts the sign-in with
(`AuthProvider.sign_in_method_id`, the `provider_id` in `auth/providers`). It is only filled by
`auth/user` and `auth/users`. The ids `builtin`, `password` and `passkey` are those of the server
itself: an auth provider with one of them is not offered.

**Changing a password.** Users who have a password, administrators included, pass it as
`current_password` when they change it for themselves with `auth/user/update`; without it or with a
wrong one the change is refused (`current_password_required`, `current_password_incorrect`) and
nothing else in the same call is changed. Wrong ones are throttled per user like failed logins are
per username. A caller with the `users.manage` scope sets the password of another user without it.

**Listing and unlinking.** `auth/user/identities` lists what a user signs in with next to a
password: its rows in `user_identities` and its Home Assistant links in one shape
(`UserIdentity`), without the subject and the claims. `auth/user/identity/unlink` removes one of
them. Users do both for themselves; for another user listing needs the `users.read` scope and
unlinking the `users.manage` scope.

- Users can not remove their own last way in, be it an identity or a passkey: with no other
  identity and no usable passkey left, and no password or one that
  [the sign-in policy](#the-sign-in-policy) switches off, the removal is refused
  (`last_sign_in_method`). The stored setting counts, also while it is not in force and
  passwords work for every user. An identity or a Home Assistant account whose auth provider is
  not loaded does not count as another one; in the Home Assistant add-on a Home Assistant
  account always counts. An administrator can remove the last one of another user. The password
  itself is never unlinked this way. Checking and removing run under one lock for identities and
  passkeys, so two removals at once leave one way in
- `auth/user/unlink_provider`, kept for older clients, removes every link of one provider type
  of another user, the password (`builtin`) included. It refuses the own account
  (`own_sign_in_unlink_refused`), so users change their own sign-ins and password by the rules
  above
- An identity that is not of the given user is refused as not found (`identity_not_found`), also
  when another user has it
- Unlinking ends no session: that is for `auth/token/revoke` and for disabling the user
- The next sign-in of an unlinked account is handled as that of a new account. By the steps
  above it is linked again to the user with its verified email address (never to an
  administrator), gets a user of its own, or is refused. A Home Assistant account goes through
  the rules of its own flow in the same way, where the link is by username

The Home Assistant provider overrides `resolve_user`: it keeps its links in `user_auth_providers`
and its own rules (see the Home Assistant login flow above).

**Purposes.** A redirect sign-in is started for one of three purposes, which the pending sign-in
carries to the callback:

- `login` (default) signs the user in
- `link` adds the identity to a user that is signed in already. That user starts it with
  `auth/authorization_url(..., purpose="link")` on its authenticated connection; a guest or service
  account can not. It needs a `code_challenge`: `auth/exchange` completes the link, only on a
  connection of the user who started it, and answers with `{"success": true}` instead of a token.
  The callback of the server links nothing itself. An identity that another user holds is refused
  (`login_identity_linked_elsewhere`)
- `test` is started by a setup flow (`AuthenticationManager.start_sign_in_test`), before its
  provider exists. The callback hands the verified identity to the flow that waits for it, or the
  reason the sign-in failed; nobody is signed in and nothing is stored. The flow ends the test
  (`end_sign_in_test`) whatever came of it. A test returns to the callback of the server, never to
  the remote app: to the address a sign-in over the same connection returns to when it does not
  ask for the app; over Ingress, which offers no redirect sign-in, to the one of a direct
  connection

### The Sign-in Policy

An administrator sets two things for the whole server:

- **Password sign-in** (`password_login_enabled`, on by default): when it is off, only
  administrators sign in with a password. The sign-in of any other user is refused with
  `password_login_disabled`, after its password was verified
- **The sign-in method that opens by itself** (`auto_launch_provider_id`, none by default): the
  login page of a client starts it right away, where it can start that method; the server's own
  `/login` page does not. It is the id a client starts the sign-in with, of a loaded auth
  provider that signs in through the browser; choosing any other is refused
  (`policy_auto_launch_invalid`). The setting is kept while its provider is not loaded:
  `auth/policy` still returns it and a save can pass it unchanged, and the login page gets none
  meanwhile

Password sign-in can be switched off while at least one enabled administrator has a usable
[passkey](#passkeys), or a linked identity or Home Assistant account at an auth provider that is
loaded, available and signs in through the browser. Otherwise that is refused
(`policy_no_admin_identity`).

Once it is switched off, it stays off for as long as an enabled administrator has a usable passkey,
or a linked identity or Home Assistant account at an auth provider that is still set up: its config
exists and is enabled, and so is the config of the provider it depends on (`hass` for the Home
Assistant sign-in). Whether that provider is loaded or reachable makes no difference, so passwords
also stay off during a start and while an identity provider is down; administrators sign in with
their password meanwhile. A provider from the community catalog counts once the catalog has
registered it, which is after the start and not in safe mode.

When that no longer holds, because the provider was removed or disabled, the administrator was
disabled or unlinked, or the External URL that its passkey works on changed, passwords work for
every user, and the log says so once. As soon as it holds again, they no longer do. This is
evaluated when a sign-in or a client asks.

The policy is about signing in with a password only. Sessions and tokens stay valid, join codes,
Ingress and [the sign-in of a device](#signing-in-a-device) work as always, and a password can still
be set and changed.

`auth/policy` returns the stored policy and whether passwords can be switched off, or, while they
are, whether that is in force (`can_disable_password_login`, `users.read` scope).
`auth/policy/update` sets both values (`users.manage` scope), and a login page gets the sign-in
methods with what is in force from `auth/signin_methods`, without a sign-in. The settings are two
rows in the `settings` table; without them the defaults hold.

### Passkeys

Users add passkeys (WebAuthn credentials) to their own account. Guests and service accounts can
not add one, by the same rule as for identities. The `fido2` library makes the options for the
browser and verifies what it returns; the server keeps the state in between.

**Where a passkey works.** A passkey belongs to one host name, its RP ID, and a browser only offers
it on a page of that host. How the client reaches the server decides which one it is:

| Connection | RP ID | Accepted origin |
|---|---|---|
| Direct | The host of the External URL, when that is `https` with a domain name | The scheme, host and any port of the External URL |
| Remote Access | `app.music-assistant.io` | `https://app.music-assistant.io` |
| Ingress | None | - |

Without an RP ID a passkey can not be added (`passkey_requires_public_url`). `auth/signin_methods`
gives the RP ID of the connection as `passkey_rp_id`, so a client can tell whether passkeys work on
the page it shows. The host a client says it used plays no part: the browser states the origin of
the page in its answer, and only the one origin in the table is accepted. All servers share the RP
ID of the remote app, so the account name in a passkey holds the name of the server.
`auth/passkey/addresses` lists the origins that passkeys of this server work on right now, whatever
the connection that asks: that of the External URL when it qualifies, and that of the remote app
while Remote Access is enabled.

**Adding one.** `auth/passkey/register/options` returns the options for the browser with a
`challenge_id`, and `auth/passkey/register/verify` takes the answer. A challenge lasts 5 minutes and
only counts for the user who asked for it. The first answer uses it up, whether that is accepted or
not; only an answer with an invalid name (`passkey_name_invalid`) can be given again. A challenge is
not bound to the connection, as a client may reconnect while the browser prompt is open. At most 100
are open at once, in memory; those of a sign-in have a limit of 100 of their own. The passkey has to
verify the user (by fingerprint, face or PIN) and be stored on the authenticator, so it can be used
without a username. Where the authenticator comes from (attestation) is not asked for. Every refused
answer gets the same error (`passkey_registration_failed`); the log has the reason.

**Signing in.** `auth/passkey/login/options` and `auth/passkey/login/verify` work the same way for
a client that is not signed in. The options name no user: the browser offers the passkeys it has for
the RP ID, and the answer tells which one was used and whose it is. It signs the user in when

- the challenge is one of a sign-in, not used before and not expired
- the server has the passkey, for the RP ID of the challenge
- the origin, the signature and the user verification are right
- it names the user that has the passkey (the user handle)
- the signature counter is higher than the last one. A passkey that has no counter always returns 0,
  which is accepted for as long as it does
- the user exists and is enabled (`user_account_disabled` for a disabled one)

Any other refusal gets the same error (`passkey_sign_in_failed`); the log has the reason. A
successful sign-in stores the counter and the time, and answers like `auth/login`. Failed ones are
throttled per connection: a client that has to wait gets `rate_limited`, and its challenge stays
usable. The sign-in policy does not limit passkeys, as it is about passwords.

**The challenge over Remote Access.** All servers share the origin of the remote app, so there an
answer is tied to one server by its challenge. For a sign-in the client does not pass the challenge
in the options to the browser, but

    SHA-256(challenge bytes + Remote ID)

with the challenge decoded from base64url and the Remote ID the client connected to as 26 ASCII
characters (`get_remote_challenge` in [passkeys.py](passkeys.py)). The server expects that value for
a sign-in that was started over Remote Access. On a direct connection, and when adding a passkey, the
challenge in the options is used as it is.

**On the login page.** `auth/signin_methods` lists the method `passkey` first when an enabled user
has a passkey for the RP ID of the connection. A client on a page of the host in `passkey_rp_id` can
use the two commands above. Any other client on a direct connection starts the method like a
redirect method, for which it has `requires_redirect: true`. Over Remote Access that is `false`, as
the address of the remote app has no page of this server; the mobile app starts it there as described
below. The method can not open by itself, and `auth/providers` does not list it.

**The passkey page.** A client that is not on the host of the External URL, such as a browser on the
local address or an app, signs in with a passkey through the redirect sign-in.
`auth/authorization_url` (or `/auth/authorize`) with the `provider_id` `passkey` starts a pending
sign-in and returns the URL of `/auth/passkey` on the External URL, with its state
([passkey_sign_in.html](../../helpers/resources/passkey_sign_in.html)). It is refused like a
provider that is not there when passkeys do not work on the External URL, over any other connection
than a direct one and for purpose `link`. The page only opens for a sign-in that returns to the server.

The page gets its options from `auth/passkey/login/options` and posts the answer of the browser with
the state in the address. The server verifies it as `auth/passkey/login/verify` does, but throttles failed tries per
pending sign-in instead of per connection, as visitors behind one reverse proxy share an address. It
answers the post as it answers `/auth/callback` after an identity provider, by the same code. Here a
one-time code holds the user, as there is no identity to resolve; `auth/exchange` still refuses a
user who was disabled or deleted meanwhile. A refused passkey shows the page again with the reason,
and the sign-in stays open until it expires. A disabled user ends it (`user_account_disabled`), and
so does Cancel, which opens `/auth/callback` with the error of a cancelled sign-in. On another
address than the External URL the page names the right one and links to it. It holds nothing about
any user and is never shown in a frame.

**The page of the remote app.** Over Remote Access the mobile app signs in with a passkey through a
page of the remote app, as the [remote app flow](#login-flow-remote-app) with `redirect_target:
"app"`. It is refused for purpose `link` and for any other `return_url` than
`musicassistant://auth/callback`. The server starts the challenge together with the pending sign-in,
which keeps its `challenge_id`, and returns

    https://app.music-assistant.io/auth/passkey/#state=<state>&challenge=<challenge>&remote_id=<Remote ID>

The values are in the fragment, so the host of the page never receives them. The page works out the
challenge to sign from the last two, as described above, so the answer counts for the server with
that Remote ID only. It returns to the app with the `state`, the `remote_id` and as `code` the answer
of the browser: the credential ID, client data, authenticator data, signature and user handle, each
in base64url and joined by dots. The app compares the Remote ID with that of its connection and calls
`auth/exchange`. The server checks the verifier of the app first and then the answer, against the
challenge of that pending sign-in, by the rules for signing in above. A refused passkey ends the
sign-in, and an answer after the 5 minutes of the challenge is refused too, although the sign-in is
pending for 10.

**Managing them.** `auth/passkey/list` and `auth/passkey/delete` work on the own passkeys, or on
those of another user with the `users.read` and `users.manage` scope. `auth/passkey/rename` is for
the own passkeys only. A passkey is listed as `usable` while its RP ID is one of this server: the
host of the External URL when that qualifies, or the remote app while Remote Access is enabled. A
change of the External URL keeps the passkeys of the former host, which work again when it is set
back. Users can not remove their own last way in, by the rule for
[unlinking an identity](#the-user-of-a-sign-in-at-an-identity-provider). Disabling a user keeps its
passkeys, deleting the user removes them. A user who becomes a guest or service account keeps them
as well, like its linked identities. An added or removed passkey sends
`AUTH_SIGNIN_METHODS_UPDATED`, as it can change the methods on the login page and what the
sign-in policy allows.

### Signing In a Device

A device on which typing is hard, such as a TV, signs in without a password: it shows a code, and a
user who is signed in on another device approves it there. The flow has the shape of the OAuth
device authorization grant (RFC 8628), with the server as the one that hands out the codes and with
its own API commands.

1. **Start**: The device calls `auth/device/start` with its name, without being signed in. It gets a
   `device_code`, a secret that it keeps to itself, and a `user_code` of 8 characters to show, with
   the `verification_url` for a QR code
2. **Approve**: The user opens the link, or types the code in the web app. `auth/device/get` returns
   what the user decides on: the code and the name of the device. Then the client calls
   `auth/device/approve` or `auth/device/deny`
3. **Poll**: Meanwhile the device calls `auth/device/poll` with its `device_code`, every `interval`
   seconds. Once the user approved, the answer is that of `auth/login`

**The link.** It opens the web app with the code in the query (`user_code`), on the address that a
join link for guests has too: the External URL, else the remote app with the Remote ID while Remote
Access is enabled, else the internal URL, which only works on the local network
(`build_web_app_url` in [guest_access.py](../../helpers/guest_access.py)).

**The life of a sign-in.** It is kept in memory only, for 10 minutes, and at most 100 are open at
once; a new one is refused with `rate_limited` meanwhile. A restart of the server ends them all. A
user decides once: from then on the code no longer works for any user. The device gets the outcome
once, and the sign-in is gone:

| `status` | Meaning |
|---|---|
| `pending` | The user has not decided yet |
| `approved` | The device is signed in; the answer holds its token and the user |
| `denied` | The user refused (`device_sign_in_denied`), or approved but may not sign in any more, like a user who was disabled meanwhile (`user_account_disabled`) |
| `expired` | The time is up, the outcome was given already or the `device_code` is unknown (`sign_in_expired`) |

**Who it signs in.** The device is signed in as the user who approved, with the role of that user.
Its token is created when the device gets the outcome, is a short-lived one like that of any other
sign-in, and carries the name of the device, so the user finds it back in the list of sessions.
Guests and service accounts can not look up, approve or deny a sign-in, by the same rule as for
passkeys and identities.

**Wrong codes.** A user code that is wrong, expired or used already gets one and the same error
(`device_sign_in_code_invalid`). Wrong user codes are throttled per user, whatever the connection,
and a right one does not lift that. A user who has to wait gets `rate_limited`, which leaves the
sign-in as it is.

There is no setting for it. [The sign-in policy](#the-sign-in-policy) does not limit it, as the user
who approves is signed in already.

### Ingress Authentication (Home Assistant Add-on)

When running as a Home Assistant add-on:
- A dedicated webserver TCP site is hosted (on port 8094) bound to the internal HA docker network only
- Ingress requests include HA user headers (`X-Remote-User-ID`, `X-Remote-User-Name`). The
  Supervisor leaves out the username for an HA account that has none, as one that signs in to
  Home Assistant only through another auth provider (OpenID Connect, command_line)
- Users are linked by username or created on first access, with the same refusals as the OAuth
  flow (step 5 above); a refused request is not signed in
- An HA account without a username is never linked by name: once Home Assistant confirms the
  user id, it gets a user of its own named after that id (with the HA display name), as on the
  Home Assistant login, and is refused if a user of that name already exists
- A user whose Music Assistant account is disabled is refused
- No password required (authentication handled by HA)
- System user created for HA integration communication

### WebSocket Authentication

1. **Connection Established**: Client connects to `/ws`
2. **Auth Command Required**: Until an `auth` command with a valid token succeeds, only public
   commands (such as `auth/login`) are accepted. Ingress connections skip this step: they are
   signed in from the HA headers on connect
3. **Token Validation**: Token validated and user context set
4. **Authenticated Session**: All subsequent commands executed in user context
5. **Auto-Disconnect**: Connection closed on token revocation or user disable

## Remote Access (WebRTC)

### Architecture Overview

Remote access enables users to connect to their Music Assistant instance from anywhere without port forwarding or VPN:

```
[Remote Client (PWA or app)]
       |
       | WebRTC Data Channel
       v
[Signaling Server] ←→ [WebRTC Gateway]
                              |
                              | WebSocket
                              v
                      [Local WebSocket API]
```

### Components

**Signaling Server** (`wss://signaling.music-assistant.io/ws`):
- Cloud-based WebSocket server for WebRTC signaling
- Handles SDP offer/answer exchange
- Routes ICE candidates between peers
- Maintains Remote ID registry

**WebRTC Gateway** ([remote_access/gateway.py](remote_access/gateway.py)):
- Runs locally as part of the webserver controller
- Connects to signaling server and registers Remote ID
- Accepts incoming WebRTC connections from remote clients
- Bridges WebRTC data channel messages to local WebSocket API
- Handles multiple concurrent sessions

**Remote ID**:
- Format: 26 uppercase letters and digits (e.g., `KDMFRYEYL3GH6YCBRKXQZRNLLA`)
- Uniquely identifies a Music Assistant instance
- Derived from the WebRTC certificate, which is made once and kept in the storage folder
- Used by remote clients to connect to specific instance

### Connection Flow

1. **Initialization**:
   - Remote access is enabled by user in settings
   - Remote ID derived from the WebRTC certificate
   - HA Link status checked (determines mode)
   - Gateway connects to signaling server with appropriate ICE servers
   - Remote ID registered with signaling server

2. **Remote Client Connection**:
   - User opens PWA (https://app.music-assistant.io) and enters Remote ID
   - PWA creates WebRTC peer connection
   - PWA sends SDP offer via signaling server
   - Gateway receives offer and creates peer connection
   - Gateway sends SDP answer via signaling server
   - ICE candidates exchanged for NAT traversal
   - WebRTC data channel established

3. **Message Bridging**:
   - Remote client sends WebSocket-format messages over data channel
   - Gateway forwards messages to local WebSocket API
   - Responses and events sent back through data channel
   - Authentication and authorization work identically to local WebSocket

### Data Channels

A single remote session multiplexes several WebRTC data channels over one peer connection.
The gateway routes each incoming channel by its label:

- **Bridged**: the channel is pumped both ways to a local WebSocket
  - `sendspin`: the built-in Sendspin server (web player)
- **Served in-process**: handled by the gateway itself, without a local WebSocket
  - `http_proxy`: proxied HTTP requests (album art and other assets)
- **Registered routes**: `register_dynamic_route(..., webrtc_channel=<name>)` accepts both
  `<name>` and `ws:<name>:<unique id>`. Live announcements use `live_announcement`.
  A visualizer uses `ws:visualizer:<id>` so a player switch can open a new channel
  while the old one closes (`milkdrop_visualizer` is another name of the same route, there
  while the MilkDrop provider is loaded). Only identical labels collide within a session.
  Each route decides how many concurrent streams it allows.

The gateway looks up registered routes on the webserver each time a channel opens, so
registrations survive gateway restarts. The API channel must be signed in first. The route
also authenticates the client as it does locally. Unknown or malformed `ws:` labels are
refused even when they arrive first.

When one of these channels or its local WebSocket closes, only that channel is torn down and
the session stays up.

A `sendspin` channel is bridged once the session's API channel is signed in, and the
permissions of that user decide which controls its player gets. A channel that opens before
the sign-in waits up to 10 seconds for it and is closed when it does not come.

The client's own API channel has no fixed label: the **first** channel with a label the server
does not recognise becomes the API channel (the frontend labels it `ma-api`) and is bridged to
`/ws`. Any **later** unrecognised label is refused, since taking it for a second API channel
would replace the live bridge and break the session. The API channel shares its lifetime with
the session: when it or its local WebSocket closes, the whole session is torn down.

A client sends a proxied request as one JSON message: `type` (`http-proxy-request`), `id`,
`method`, `path`, `headers` and an optional `body`, base64-encoded. The gateway decodes the body
and sends it with the local request; a body that does not decode is answered with a 400. Older
gateways drop the body, so a client sends one only to a server at `API_SCHEMA_VERSION >= 138`.
A request is never split: on `http_proxy` the gateway ignores `__chunk__` frames, and on `ma-api`
a reassembled message goes to the local API, not to the proxy. So the whole request, its base64
body included, has to fit in one message of the channel's `max_message_size` (below), and a
client refuses a larger body before it sends it; the frontend keeps a relayed body under 64 KiB.

Proxied HTTP requests are answered on the channel they arrived on. That is what keeps older
clients working: they send `http-proxy-request` over `ma-api` and get the response back there,
so the gateway needs no version negotiation of its own.

The reply is framed to suit that channel. On `ma-api` it is one JSON message with the body
hex-encoded, which costs about 2.7x the image once the oversized-message chunking below is
applied on top. `http_proxy` carries nothing else, so there the reply is a JSON header
(`type`, `id`, `status`, `headers`, `size`) followed by the body as raw binary messages — the
image costs its own size and no more. Those binary messages carry no request id, so the
gateway holds the channel for a whole reply: replies go out one at a time rather than
interleaving, which a channel that sends one message at a time would do anyway. A client that
stops draining is given a bounded time per frame, after which the reply is abandoned where it
stands — so a reply can end short of its announced `size`, and the next header is what follows.

`ma-api` and `http_proxy` size their bulk frames to the channel's `max_message_size`, the lower of
our own 256 KiB ceiling and what the peer advertises in its SDP — and libdatachannel assumes
only 64 KiB when it advertises nothing. On `http_proxy` that bounds the binary body frames. On
`ma-api` any message over 64 KiB — or over the cap, whichever is lower — is split into
`__chunk__` frames (`id`, `seq`, `count`, `b64`) the client reassembles by group id. A client
therefore has to expect chunking well before the cap: pieces are 64 KiB by preference, sized
down only when the cap cannot fit that much base64 plus the frame's JSON envelope.

A client may split an oversized command on `ma-api` into the same frames, sent in order and one
message at a time, and the gateway reassembles them before forwarding. A chunk frame out of
sequence, one that does not decode, or a message of 4 MiB or more closes the session, since the
local WebSocket would reject a message that large. Servers without this reassembly close the
session on any chunk frame, so a client should only chunk what the channel could not carry whole.

**Adding a new label** is not backwards compatible by itself: servers from before the routing
table mistake an unknown label for the API channel, which breaks the entire remote session
instead of just the new feature. A client must therefore feature-detect on `schema_version`
from `server_info` before opening one: `http_proxy` requires `API_SCHEMA_VERSION >= 49`, `ws:`
channels `>= 134` and `visualizer` `>= 150`. Bump
`API_SCHEMA_VERSION` ([constants.py](../../constants.py)) when adding a label and gate the
client on the new value.

### Sign-ins of a Provider Setup

The setup of a provider can send the user to a service to sign in, after which the service sends
the browser back to `SetupSession.callback_url`. That has to be an address the user can open from
where they are, so it follows the connection of the client that started the setup:

| The client is connected over | The browser returns to |
| --- | --- |
| The Internal URL | `/setup_flow/callback/<flow id>` on the Internal URL |
| The External URL | `/setup_flow/callback/<flow id>` on the External URL |
| Remote Access | `https://app.music-assistant.io/setup/callback/?flow=<Remote ID>.<flow id>` |
| Home Assistant Ingress, opened on a local address | `/setup_flow/callback/<flow id>` on the Internal URL |
| Home Assistant Ingress, opened on an internet address | The page of Remote Access while that is connected, else the External URL, else the Internal URL |

The page on app.music-assistant.io connects to the server over WebRTC and requests the callback path
with an `http-proxy-request`. That needs no sign-in, since the browser that comes back from the
service can be another one than the app runs in: the flow id, which cannot be guessed, is what
gives access, the same as at home. Anyone can link to the page with the Remote ID of their own
server, so it asks the user to confirm before it delivers anything. The gateway leaves the query of
a proxied request out of its log, as it holds the authorization code.

A sign-in page that the server serves itself (Apple Music, Alexa) is on `SetupSession.server_url`.
Away from home without an External URL that is the Internal URL, so these two only work at home.

### ICE Servers (STUN/TURN)

NAT traversal is critical for WebRTC connections. Music Assistant uses:

- **STUN servers**: Servers for discovering public IP addresses and port mappings
- **TURN servers**: Relay servers for cases where direct peer-to-peer connection fails

**Basic Mode (Public STUN):**
- `stun:stun.home-assistant.io:3478` (Home Assistant public STUN)
- `stun:stun.l.google.com:19302` (Google public STUN)
- `stun:stun1.l.google.com:19302` (Google public STUN backup)
- `stun:stun.cloudflare.com:3478` (Cloudflare public STUN)

Most connections succeed with public STUN servers alone, but they may fail in:
- Symmetric NAT configurations
- Corporate firewalls that block UDP
- Networks with restrictive firewall policies

**Optimized Mode (HA Link):**
- STUN/TURN servers provided by Home Assistant Link
- Includes TURN relay servers for guaranteed connectivity

### Availability

Remote access is available to all users:
- **Basic Mode**: Always available, no subscription required
- **Optimized Mode**: Requires active Home Assistant Link subscription

### API Endpoints

**`remote_access/info`** (WebSocket command):
Returns remote access status:
```json
{
  "enabled": true,
  "running": true,
  "connected": true,
  "remote_id": "KDMFRYEYL3GH6YCBRKXQZRNLLA",
  "using_ha_cloud": false,
  "signaling_url": "wss://signaling.music-assistant.io/ws"
}
```

**`remote_access/configure`** (WebSocket command, admin only):
Enable or disable remote access:
```json
{
  "enabled": true
}
```

## Request Flow

### HTTP Request Flow

```
HTTP Request → Webserver → Command Handler → Response
                                |
                                └─ get_authenticated_user()
                                   ├─ Ingress? → Auto-authenticate with HA headers
                                   └─ Regular? → Validate Bearer token
```

### WebSocket Request Flow

```
WebSocket Connect → WebsocketClientHandler
                           |
                           ├─ auth command → Validate token → Set user context
                           └─ Other commands → Check auth/scope → Execute → Respond
```

### Remote WebRTC Request Flow

```
Remote Client → WebRTC Data Channel → Gateway → Local WebSocket API
                                         |
                                         └─ Message forwarding (bidirectional)
```

### What a Client Receives

Every result, error and event goes to a client serialized inside `api_output_context`
([helpers/api_output.py](helpers/api_output.py)): the websocket serializes in an executor thread
(or inline for an event), the `/api` route and its error responses inline. While it is bound, the
`__post_serialize__` hooks of the models inject image proxy ids, localize texts for the locale of
the client and name each queue by the id of its player (`player_id_for` of the player queues
controller): `PlayerQueue.queue_id`, `QueueItem.queue_id`, `PlayerQueueConfig.queue_id`,
`PlayerMedia.source_id` and `Player.active_source`. The websocket sends an event about a queue
with the id of its player as `object_id`, and filters it on that id. Inside the server a queue
keeps its own id: the context is bound only around the serialization, and only the task (or
thread) that serializes gets player ids, so a task started meanwhile still saves a queue under
its own id. Ids that devices hold, such as the queue id in a stream URL, are not mapped.

The text of an error is not a model, so it gets no hook: code that raises an error for a client
names the queue by its player itself. The websocket sends the text of an unexpected error as it
is, and a command for a queue the server does not hold fails with the id of that queue as its
text; `client_error_text` gives that text with the id of the player.

### Browser and App Players

The web player of the frontend and the local player of the mobile app are Sendspin clients that
only reach the webserver. The webserver forwards their Sendspin connection to the built-in
Sendspin server: the `/sendspin` route ([sendspin_proxy.py](sendspin_proxy.py)) for a direct or
Ingress client, the `sendspin` data channel for a remote access session.

Such a player belongs to the browser or app it runs in. Its own session may always use it, also
when its user has a player filter or is a guest who listens in on a party. For that, the
webserver binds the player to the API connections of the same browser or app:

1. While it forwards a Sendspin connection, the webserver keeps its own connection to the
   Sendspin server on record, together with what tells the API connections of that browser or
   app: the access token on `/sendspin`, the Home Assistant user and browser key over Ingress,
   the session over remote access (its API connection is the one the gateway opened for it).
2. The Sendspin provider reports every client that connects to its server, with the socket
   address it connected from.
3. When that is the address a forwarded connection was dialed from, the player is kept on the
   record of that connection and bound to the API connections of that browser or app.
4. An API connection of that browser or app that signs in while the forwarded connection lasts
   is bound to the player on that record. So a browser or app keeps its player when its API
   connection reconnects, or when it opens another one, such as a second tab. Over remote access
   the player stays with its session: a second tab is a session of its own, and a session ends
   together with its API channel.

The binding follows the connection a player came in over, so a client that connects to the
Sendspin server directly is bound to nothing.

A connection forwarded over `/sendspin` is also on record with the user it signed in as, and
with its access token when it has one. It is closed together with the API connections of that
user or token, after which the player reconnects and is forwarded with the access its user has
then. Over remote access the record holds neither: a session ends together with its API
connection, and its Sendspin connection with it.

## Security Considerations

### Authentication

- **Mandatory authentication**: All API access requires authentication, except Ingress and the
  few public commands marked `authenticated=False` (such as `auth/login`)
- **Signed tokens**: HS256 JWTs signed with a random per-server secret, each backed by an `auth_tokens` row so it can be revoked
- **Password hashing**: PBKDF2-HMAC-SHA256 with user- and server-specific salts
- **Rate limiting**: Progressive delays on failed login attempts, with a password or a passkey, and
  on wrong current passwords. A password sign-in counts as failed from the moment it starts until
  it succeeds, so attempts that arrive at the same time share one limit
- **Identity providers**: A user is found by the issuer and subject of an identity, or once by an
  email address the identity provider verified. Trusting `email_verified` means trusting the
  identity provider: one that lets its users set a verified address of their choice lets them
  sign in as the user who holds that address, as long as that user has no identity of that issuer
  and is no administrator
- **Linking a sign-in**: A sign-in to link is completed on a connection of the user who started it,
  which also proves with its code verifier that it started this sign-in. In the setup flow of a
  provider, the administrator sees which account signed in before linking it. An identity that a
  user holds already is never moved to another user
- **Passkeys**: The server stores the public key only. A new passkey is accepted from the one origin
  that belongs to the connection, for the user who asked for it, and not from a page in a frame of
  another origin. A sign-in follows the same rules, and over Remote Access its answer counts for the
  server with the Remote ID that the client connected to only
- **Devices**: A device is signed in by a user who is signed in already. The code a user types does
  not give the device its token: that takes the secret that only the device has
- **Token expiration**: Short-lived (30 days sliding, 90 days max), guest (1 day) and long-lived (1 year) tokens supported

### Authorization

- **Role-based access**: Each user holds one (builtin or custom) role, which grants its scopes
- **Command-level enforcement**: API commands can require a specific scope
- **Player filtering**: Users can be restricted to specific players. The player of their own
  browser or app is always available to them
  ([Browser and App Players](#browser-and-app-players)). Which music sources a
  user may see is not set on the user: it follows from the owner and sharing on each source
  (`config/providers/set_access`)
- **Token revocation**: Immediate WebSocket disconnect on token revocation
- **Tokens for one resource**: `create_token` can bind a token to the URL of one resource, which is
  a signed claim of the token (`resource`). `authenticate_with_token` accepts it only when its
  caller names that resource, so every other API and WebSocket refuses it. It is accepted by its
  claims only, never by its hash as a legacy token is. The OAuth sign-in of the
  [MCP server](../../providers/mcp_server/README.md) makes these

### Network Security

**Local Network:**
- Webserver is unencrypted (HTTP) by design (runs on local network)
- Users should use reverse proxy or VPN for external access
- Never expose webserver directly to internet

**Remote Access:**
- End-to-end encryption via WebRTC (DTLS/SRTP)
- Authentication required (same as local access)
- Signaling server only routes encrypted signaling messages
- Cannot decrypt or inspect user data

### Data Protection

- **Token storage**: `auth_tokens` stores only a SHA-256 hash of each token; the Home Assistant
  integration token is kept in plain text in `settings`, so it can be announced again
- **Password storage**: PBKDF2-HMAC-SHA256 with user- and server-specific salts
- **Session cleanup**: Expired tokens are deleted when used, and a daily cleanup removes expired
  short-lived tokens
- **User disable**: Immediate disconnect of all user sessions

## Development Guide

### Adding New Authentication Providers

A sign-in that sends the browser elsewhere is a provider of type `auth` in
`music_assistant/providers/`, like `hass_auth` and `oidc`:

1. Create the provider with a class that inherits from `AuthProvider`
   ([models/auth_provider.py](../../models/auth_provider.py))
2. Implement `build_authorization_url(pending)`, which returns the URL the browser opens, and
   `complete_authorization(pending, params)`, which turns the parameters of the callback into a
   verified `ExternalIdentity`. Both raise a `LoginFlowError` with the translation key of the
   reason when they can not; its message is shown to the user, so details belong in the log
3. Override the optional members where needed: `sign_in_method_id`, `sign_in_label` and `icon`
   (the button), `login_provider_type` (the type clients know it by), `uses_nonce`,
   `requires_https_callback`, `sign_in_available` and `unavailable_reason`, and
   `supports_remote_app()`. `get_sign_in_method()` describes the sign-in method to clients from
   these
4. The provider returns who signed in; `resolve_user(identity, pending)` decides which user that
   is. Its default looks up the linked identity (see The User of a Sign-in at an Identity
   Provider). Override `provisioning` to let it create users, and `resolve_user` only for a
   provider that keeps its own account links, as `hass_auth` does. Such an override refuses with
   `AuthenticationFailed` and handles a sign-in with the purpose `link` itself
5. The provider is not registered anywhere: the authentication manager works with every loaded
   auth provider. It leaves one whose sign-in is unavailable out of `auth/providers`, but still
   asks it to start or complete a sign-in, so the user gets its reason. `auth/signin_methods`
   lists it with that reason

An enabled auth provider loads before the server state is `RUNNING`, in safe mode too. One that
depends on another provider, like `hass_auth` on `hass`, loads as soon as that provider has
loaded, ahead of its other dependents, and unloads with it. An auth provider that fails to load
does not stop the start. Every load and unload sends `AUTH_SIGNIN_METHODS_UPDATED`, and an unload
drops the pending sign-ins and the one-time codes of that provider.

The built-in username/password sign-in is a `LoginProvider` in
[helpers/auth_providers.py](helpers/auth_providers.py), registered in
`AuthenticationManager._setup_login_providers()`.

### Adding New API Endpoints

1. Define route handler in [controller.py](controller.py) (for HTTP endpoints)
2. Use `@api_command()` decorator for WebSocket commands (in respective controllers)
3. Specify authentication requirements: `authenticated=True` and/or `required_scope=Scope.<SCOPE>` (or a tuple of scopes, one of which the caller needs)
4. Optionally set `allow_impersonation=True` to let callers execute the command on behalf of
   another user via the injected `user` argument (requires the `users.impersonate` scope
   when targeting another user). The impersonated user must hold the command's
   `required_scope` as well, so impersonation never grants more than that user's own role.
   Inside the handler, `get_current_user()` is the impersonated user; any music provider
   resolved for the caller must be one of that user's music sources
   (`mass.music.get_visible_provider` / `resolve_visible_provider`, which leave the other
   provider types unrestricted), never the plain `mass.get_provider` lookup
5. Give an argument that takes a player or queue id one of the names in `PLAYER_ID_ARGUMENTS`
   ([helpers/api.py](../../helpers/api.py)). A player keeps answering to its legacy ids, and
   it is in those arguments that every API transport resolves them before the handler runs.
   An argument that takes a queue also needs its name in `QUEUE_ID_ARGUMENTS`: a client names
   a queue by the id of its player, and only an argument named there reaches the handler with
   the id of that player's queue.
   `source` and `source_id` are the exception: they also take source ids that are no queue,
   so the players controller resolves them, not the dispatcher

### Testing Authentication

1. **Local Testing**: Use `/setup` to create admin user, then `/auth/login` to get token
2. **HTTP API Testing**: Use curl with `Authorization: Bearer <token>` header
3. **WebSocket Testing**: Connect to `/ws` and send auth command with token
4. **Role Testing**: Create users with different roles and test access restrictions

### Common Patterns

**Getting current user in command handler:**
```python
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user


@api_command("my_command")
async def my_command():
    user = get_current_user()
    if not user:
        raise AuthenticationRequired("Not authenticated")
    # ... use user ...
```

**Getting current token (for revocation):**
```python
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_token


@api_command("my_command")
async def my_command():
    token = get_current_token()
    # ... use token ...
```

**Requiring a scope:**
```python
from music_assistant_models.auth import Scope


@api_command("admin_only_command", required_scope=Scope.CONFIG_CORE_WRITE)
async def admin_command():
    # Only users whose role grants the config.core.write scope can call this
    pass
```

A tuple of scopes (`required_scope=(Scope.CONFIG_PROVIDERS_OWN, Scope.LIBRARY_WRITE)`) means the
caller needs one of them. `required_scope=Scope.ALL` (`*`) means administrators only: only the
builtin admin role holds it, and a custom role can not be granted it.

Scopes are granted to users through their role, see `ROLE_SCOPES` in
[helpers/auth_middleware.py](helpers/auth_middleware.py) for the builtin role definitions.

**Starting work that outlives a command:**
The calling user is held in ContextVars, and every task, timer and server connection handler
keeps the context it is created in. A listener, reconnect or server started inside a user's
command would act as that user for as long as it runs: the commands it later sends for a device
would be logged as that user, checked against their player access, and playback it starts would
be theirs. Start such work inside `system_auth_context()`, so it runs as the server:
```python
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context

with system_auth_context():
    self._listen_task = self.mass.create_task(self._listen())
```

Event subscribers, provider (re)loads, discovery callbacks, and the `on_attach` and
`on_config_updated` hooks the players controller calls when it attaches a protocol or applies its
saved settings already run as the server.

### Database Migrations

A new table that needs no data conversion only goes in `_create_database_tables()` and its indexes in
`_create_database_indexes()` ([auth.py](auth.py)). Both run at every start and create what is
missing, so every database gets the table without a version step.

For any other change of the auth database schema:
1. Increment `DB_SCHEMA_VERSION` in [auth.py](auth.py)
2. Add migration logic to `_migrate_database()` method
3. Test migration from previous version
4. Consider backwards compatibility

### Testing Remote Access

1. **Enable Remote Access**: Toggle remote access in settings UI or via API
2. **Verify Remote ID**: Check webserver config for generated Remote ID
3. **Test Gateway**: Check logs for "Starting remote access in basic/optimized mode" message
4. **Test Connection**: Use PWA with Remote ID to connect externally
5. **Monitor Sessions**: Check `remote_access/info` command for status and mode
6. **Test Mode Switching**: Enable/disable HA Link and verify automatic mode switching

## File Structure

```
webserver/
├── __init__.py                         # Module exports
├── controller.py                       # Main webserver controller
├── auth.py                             # Authentication manager
├── identities.py                       # External identities of users and the user they sign in
├── device_sign_in.py                   # Sign-ins of devices that a user approves elsewhere
├── passkeys.py                         # Passkeys of users and the browser prompts that add and use them
├── sign_in_policy.py                   # Who may use a password and which sign-in opens by itself
├── websocket_client.py                 # WebSocket client handler
├── sendspin_proxy.py                   # Authenticated WebSocket proxy to the Sendspin server
├── api_docs.py                         # API documentation generator
├── README.md                           # This file
├── helpers/
│   ├── api_output.py                   # Resolvers that shape what a client receives
│   ├── auth_middleware.py              # HTTP/WebSocket auth helpers
│   ├── auth_providers.py               # Authentication providers
│   ├── login_flow.py                   # Pending sign-ins, transport and PKCE verification
│   ├── ssl.py                          # SSL certificate helpers
│   └── ws_handshake.py                 # Login of the websocket routes for audio and the visualizer
└── remote_access/
    ├── __init__.py                     # Remote access manager
    └── gateway.py                      # WebRTC gateway implementation
```

## Additional Resources

- [API Documentation](http://localhost:8095/api-docs) - Auto-generated API docs
- [Commands Reference](http://localhost:8095/api-docs/commands) - List of all API commands
- [Schemas Reference](http://localhost:8095/api-docs/schemas) - Data model documentation
- [Swagger UI](http://localhost:8095/api-docs/swagger) - Interactive API explorer

## Contributing

When contributing to the webserver/auth system:
1. Follow the existing patterns for consistency
2. Add comprehensive docstrings with Sphinx-style parameter documentation
3. Update this README if adding significant new features
4. Test authentication flows thoroughly
5. Consider security implications of all changes
6. The API documentation will be auto updated if adding new commands (based on docstrings and type hints)

---

*This architecture document is maintained alongside the code and should be updated when significant changes are made to the provider's design or functionality.*
