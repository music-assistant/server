# OpenID Connect sign-in

Lets users sign in to Music Assistant at an OpenID Connect identity provider. Each instance is one
identity provider with one client registration.

## Layout

| File | Holds |
|---|---|
| `__init__.py` | The provider: the sign-in method it offers, its options and its availability |
| `sign_in.py` | The two halves of a sign-in at one identity provider (`OIDCSignIn`), which the provider and the setup flow share |
| `identity.py` | Verified claims to the `ExternalIdentity` core works with |
| `provisioning.py` | The options that say whether a sign-in without a user gets one, and with which role |
| `setup_flow.py` | Choosing, finding and checking the identity provider, the client, who can sign in, and the test of the sign-in |
| `presets.py` | Defaults for the identity providers the setup flow knows |
| `music_assistant/helpers/oidc.py` | The protocol: discovery, signing keys, code exchange, ID token checks |

The provider returns who signed in. Core decides which user that is, from the identities that are
linked to users and from the provisioning options of the provider (see Who signs in).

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

## Who signs in

Core finds the user of an identity (`IdentityManager.resolve_federated_user`, described in
the [webserver README](../../controllers/webserver/README.md)). In short:

1. The user the identity is linked to, by issuer and subject.
2. Else the user whose email address the identity provider gave as verified. An administrator
   stores that address for the user. The identity is linked from then on. A user who is already
   linked to another account at the same identity provider is not matched: the sign-in fails with
   `login_email_linked_elsewhere`. Neither is an administrator, who links the sign-in in their
   profile or with the test of the setup: until then it fails with `login_admin_not_linked`.
3. Else a new user, when `create_users` is on. Its role is that of the first entry of
   `role_mapping` whose group the identity is in, else `default_role`.
4. Else nobody: the sign-in fails with `login_no_account`.

A username never links, and a disabled user is refused. The role mapping counts when the user is
created; later sign-ins do not change the role. A user who is signed in links a sign-in to their own
account by starting it with the purpose `link`. The profile of the web app offers that on a direct
connection to a secure address (https or localhost), and through the remote app for a sign-in
method that can return there.

An entry of `role_mapping` is `group=role`. The role is the name of a role (`Administrator`,
`User`, or a custom role; case does not matter) or its id; the part after the last `=` is the
role, so a group name may hold one. The roles `guest` and `service` can not be given. The options
refuse a new entry with another form or an unknown role. An entry that is stored stays, also when
its role is renamed or deleted and other options are changed: a member of its group then gets no
user (`login_role_unavailable`, with the role in the log) instead of the default role. A stored
mapping that can not be read turns creating users off.

## Setup

1. `preset`: the identity provider, for its defaults.
2. `issuer`: the issuer URL, which is checked by reading its discovery document.
3. `client`: the client ID and secret, with the redirect URIs to register: a single one to copy,
   several as a list.
4. `provisioning` (a new instance only): `create_users`, `default_role` and `role_mapping`. A
   mapping that can not be used is refused with `role_mapping_invalid` or `role_unknown`. Later
   these are changed in the settings of the provider.
5. `test`: whether to test the sign-in before anything is saved. The browser is sent to the
   identity provider (`test_sign_in`) with the settings of the flow, and the flow shows the claims
   that came back (`test_result`): `sub`, the username, display name and groups claims, `email`
   and `email_verified`. The user who runs the setup can link that sign-in to their own account,
   unless another user holds it. A test that fails shows why on the `test` step, with the keys of
   What a failed sign-in says, `idp_refused` when the identity provider turned the sign-in down,
   or `test_timed_out` after 10 minutes. It can be repeated or left out; it never ends the setup.
6. The last step says whether the sign-in was linked (`finish_linked`, `finish_not_linked`) when
   the user could choose that.

A test signs nobody in and stores nothing. It returns to the server itself, also when the setup runs
in the remote app: to the address that a sign-in which the remote app did not start returns to over
the same connection (see Redirect URIs). That address must be registered as a redirect URI. Over
Ingress, which offers no sign-in, it returns to the base URL, or to the External URL for an identity
provider that needs https. The browser has to reach that address.

## Redirect URIs

A sign-in that the remote app starts returns to the app, at
`https://app.music-assistant.io/auth/callback/`. Any other returns to `/auth/callback` on one of
two addresses: the External URL for a sign-in that started there or over Remote Access, else the
base URL. A sign-in that started on any other address, such as `http://localhost:8095`, returns
to the base URL as well. The identity provider only accepts addresses that are registered for
the client, so the setup flow lists them all, with the address of the remote app for a public
issuer. It takes them from the function a sign-in uses
(`WebserverController.get_auth_callback_base`).

Google only accepts an https address. Its preset needs an https External URL to be set up, and
every sign-in that the remote app does not start returns to that one. Without it such a sign-in
is refused with `https_external_url_required`.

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
| `create_users` | off | Whether a sign-in that no user is linked to gets a new user |
| `default_role` | `user` | The role of a new user whose groups have no entry in `role_mapping` |
| `role_mapping` | empty | Entries of the form `group=role`; the first whose group the identity is in gives the role of a new user |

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
- **The identity provider refuses the redirect URI**: register every address the setup flow lists
  (reconfigure shows them again): the base URL and the External URL of Music Assistant, each with
  `/auth/callback` behind it, and the address of the remote app. See Redirect URIs above.
- **"The identity provider did not accept the sign-in of Music Assistant"**: look for "refused" in
  the log. `invalid_client` means that the client ID, the secret or the way the client
  authenticates is wrong: a client that was set up without its secret is sent as a public client.
  `invalid_grant` means that the code was used before or has expired, or that the redirect URI
  differs from the one the code was issued for.
- **"The answer of the identity provider could not be verified"**: look for "refused" in the log. A
  check on `exp` or `iat` that fails means that the clocks differ by more than 60 seconds.
- **The provider signs with HS256**: choose a signing key for the application at the provider.
  Music Assistant only accepts RSA and elliptic curve signatures.
- **"No Music Assistant account belongs to this sign-in"**: the identity is not linked, no user
  holds its email address as verified, and `create_users` is off. Store the email address for the
  user, let the user link the sign-in, or turn `create_users` on. The test of a reconfigure shows
  whether the identity provider sends `email_verified`.
- **"An administrator account has your email address"**: that administrator has to link the
  sign-in. Sign in to Music Assistant another way as that administrator. Then link the sign-in in
  your profile, on a secure address (https or localhost), or reconfigure the provider, test the
  sign-in and link it to your account.
- **"The Music Assistant account with your email address already belongs to another account"**: the
  user is linked to another account (`sub`) at this identity provider, for example one that was
  deleted and created again there. The log names the user.
- **A new user did not get the role of its group**: run the test of a reconfigure and look at the
  groups claim, which ends in an ellipsis when it is too long to show in full. No groups means
  that the scope or the claim name is wrong, or that the identity provider does not send groups for
  this client. A user that exists keeps its role.
- **"No account could be created the way this sign-in method is set up"**: the role for this
  user no longer exists. The log names it; correct `default_role` or `role_mapping`.
- **The same refusal comes back at once**: the identity provider remembers who is signed in there.
  Sign out at the identity provider to use another account.
- **The test does not come back**: the identity provider refused the redirect URI, or the browser
  can not reach the address it was sent back to. See Setup above.
