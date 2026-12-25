# OpenID Connect sign-in

Lets users sign in to Music Assistant at an OpenID Connect identity provider. Each instance is one
identity provider with one client registration.

## Layout

| File | Holds |
|---|---|
| `__init__.py` | The provider: the sign-in method it offers and the two halves of a sign-in |
| `identity.py` | Verified claims to the `ExternalIdentity` core works with |
| `setup_flow.py` | Choosing, finding and checking the identity provider, and the client |
| `presets.py` | Defaults for the identity providers the setup flow knows |
| `music_assistant/helpers/oidc.py` | The protocol: discovery, signing keys, code exchange, ID token checks |

The provider verifies who signs in. No user can be linked to an OpenID Connect identity yet, so its
`resolve_user` refuses every sign-in after that. Until then only a server in development mode can
set up the provider; any other one ends the setup flow with `sign_in_not_supported`.

## A sign-in

1. Core starts a sign-in (`PendingLogin`) with a state, a PKCE verifier and a nonce, and asks the
   provider for the URL the browser opens.
2. The browser returns to `/auth/callback`. Core finds the sign-in by its state and hands the
   parameters to the provider.
3. The provider checks the `iss` parameter (RFC 9207), exchanges the code and verifies the ID token.
   Claims the ID token leaves out are read from the UserInfo endpoint, when the provider has one.
   The sign-in fails when that request does: an account without its groups or username would be
   the wrong one.
4. The claims become an `ExternalIdentity`. A user is identified by issuer and subject, never by
   username or email address.

A sign-in from the remote app returns to the app, which only hands over the code. There is no `iss`
to check then; state, PKCE, nonce and the issuer in the ID token still are. The remote app is
offered only when the issuer is on a public address.

PKCE with S256 is sent to every provider. A provider that lists its code challenge methods must
list S256; one that lists none is used as well.

## Redirect URIs

The browser returns to `/auth/callback` on one of two addresses: the External URL for a sign-in
that started there or over Remote Access, else the base URL. A sign-in that started on any other
address, such as `http://localhost:8095`, returns to the base URL as well. The identity provider
only accepts addresses that are registered for the client, so the setup flow lists them all, with
the address of the remote app for a public issuer. It takes them from the function a sign-in uses
(`WebserverController.get_auth_callback_base`).

Google only accepts an https address. Its preset needs an https External URL to be set up, and
every sign-in returns to that one. Without it the sign-in is refused with
`https_external_url_required`.

## What a failed sign-in says

The user reads one sentence, without addresses or tokens. The log has the cause, at warning level
("Sign-in with ... refused"), with the `error` and `error_description` the provider answered with.

| Translation key | The step that failed |
|---|---|
| `idp_unreachable` | The provider could not be reached, or answered with a server error (5xx) |
| `idp_misconfigured` | Discovery or the key set no longer fits what was set up: another issuer, a missing endpoint, no usable signing algorithm, the client authentication is no longer supported |
| `idp_iss_mismatch` | The response names another issuer, or none where the provider says it does |
| `token_exchange_failed` | The token endpoint refused the code or the client (`invalid_grant`, `invalid_client`) |
| `id_token_invalid` | A check of the ID token failed: signature, issuer, audience, nonce, time |
| `userinfo_failed` | UserInfo was refused, or is of another subject than the ID token |

## Settings

The setup flow stores these, encrypted, and only a reconfigure changes them:

| Key | Meaning |
|---|---|
| `preset` | The chosen identity provider, for the button label, the icon and defaults |
| `issuer` | Exactly as the discovery document has it, as the ID token must match it |
| `client_id`, `client_secret` | The registered client; no secret for a public client |
| `token_endpoint_auth_method` | With a secret, picked from what the provider lists: `client_secret_basic`, then `client_secret_post`. Without a secret `none`, whether the provider lists it or not |
| `verify_ssl` | Whether to check the certificate of the provider (default on) |

These are options, which can be changed at any time:

| Key | Default | Meaning |
|---|---|---|
| `scopes` | `openid profile email` (with `groups` for Authelia and Pocket ID) | What to ask for |
| `username_claim` | `preferred_username` | Claim with the username |
| `display_name_claim` | `name` | Claim with the name to show |
| `groups_claim` | `groups` | Claim with the groups: a list, or a comma or space separated text |

A reconfigure keeps the stored secret when the field stays empty, unless the issuer or the client ID
changed: a secret is never sent to another provider than the one it was entered for.

## Availability

An identity provider that can not be used does not fail the load. Its sign-in method is then
unavailable, with `idp_unreachable` for a provider that is down and `idp_misconfigured` for one
whose discovery document no longer fits. It is left out of `auth/providers`, so the login page
shows no button for it, and listing the login providers tries again at most once every 60
seconds. The log has the cause, at warning level when the state changes.

Whether the identity provider is available is found out when the provider loads, and again when
a sign-in starts and the discovery document, which is kept for an hour, has to be fetched. A
provider that goes down in between keeps its button until then, and the browser ends on an
address that does not answer.

The signing keys are kept for an hour. An unknown key ID fetches them again, at most once every 30
seconds, and a fetch that fails keeps the keys that are there for another 30 seconds.

## Troubleshooting

- **There is no button for the provider**: look for "is not available to sign in with" in the log.
  It names the address that failed and why.
- **The identity provider refuses the redirect URI**: register the base URL and the External URL of
  Music Assistant, each with `/auth/callback` behind it. See Redirect URIs above.
- **"The identity provider did not accept the sign-in of Music Assistant"**: look for "refused" in
  the log. `invalid_client` means that the client ID, the secret or the way the client
  authenticates is wrong: a client that was set up without its secret is sent as a public client.
  `invalid_grant` means that the code was used before or has expired, or that the redirect URI
  differs from the one the code was issued for.
- **"The answer of the identity provider could not be verified"**: look for "refused" in the log. A
  check on `exp` or `iat` that fails means that the clocks differ by more than 60 seconds.
- **The provider signs with HS256**: choose a signing key for the application at the provider.
  Music Assistant only accepts RSA and elliptic curve signatures.
