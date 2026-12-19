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

The provider decides nothing about accounts. It returns who signed in; core decides which user that
is.

## A sign-in

1. Core starts a sign-in (`PendingLogin`) with a state, a PKCE verifier and a nonce, and asks the
   provider for the URL the browser opens.
2. The browser returns to `/auth/callback`. Core finds the sign-in by its state and hands the
   parameters to the provider.
3. The provider checks the `iss` parameter (RFC 9207), exchanges the code and verifies the ID token.
   Claims the ID token leaves out are read from the UserInfo endpoint.
4. The claims become an `ExternalIdentity`. A user is identified by issuer and subject, never by
   username or email address.

A sign-in from the remote app returns to the app, which only hands over the code. There is no `iss`
to check then; state, PKCE, nonce and the issuer in the ID token still are. The remote app is
offered only when the issuer is on a public address.

## Settings

The setup flow stores these, encrypted, and only a reconfigure changes them:

| Key | Meaning |
|---|---|
| `preset` | The chosen identity provider, for the button label, the icon and defaults |
| `issuer` | Exactly as the discovery document has it, as the ID token must match it |
| `client_id`, `client_secret` | The registered client; no secret for a public client |
| `token_endpoint_auth_method` | Picked from what the provider supports: `client_secret_basic`, then `client_secret_post`; `none` without a secret |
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

An identity provider that can not be reached does not fail the load. The sign-in method is then
listed as unavailable (`idp_unreachable`), and listing the methods tries again at most once every 60
seconds. The log has the cause, at warning level when the state changes.

## Troubleshooting

- **The button is greyed out**: look for "is not available to sign in with" in the log. It names the
  address that failed and why.
- **The identity provider refuses the redirect URI**: register the address you open Music Assistant
  on, with `/auth/callback` behind it. The setup flow lists the ones that are known.
- **"The answer of the identity provider could not be verified"**: look for "refused" in the log. An
  HTTP 400 or 401 from the token endpoint means that the client ID, the secret or the way the client
  authenticates is wrong. A check on `exp` or `iat` that fails means that the clocks differ.
- **The provider signs with HS256**: choose a signing key for the application at the provider.
  Music Assistant only accepts RSA and elliptic curve signatures.
