# Move the sign-in origin

Cerulean-hosted Nest's canonical origin is `https://nest.cerulean.works`. It
serves the Web Console, browser sign-in, CLI approval, invitation links and
`nest login`, and is served by the **Release** deployment. SDK calls to Release go
to `grpc.nest.cerulean.works:443` over verified TLS, or on the Tailnet to
Release's own node. The **Main** (development and staging) deployment has its
own origin, `https://main.nest.cerulean.works`, and its own database. The earlier
origin, `https://auth.nest.cerulean.works`, is **retired** (see
[Retired: `auth.nest.cerulean.works`](#retired-authnestceruleanworks)).

This page covers four things:

- the two deployments and which sessions reach which Controller;
- the retirement of `auth.nest.cerulean.works`, and what users do about it;
- the Google OAuth client the two deployments share for now;
- the generic same-deployment move (`NEST_AUTH_LEGACY_ORIGINS`) for any Nest,
  including a self-hosted one.

Everything is environment-first. The image needs no change, and nothing here
changes DNS, the Google OAuth client, a deployment or `HOSTED_PROFILE_DEFAULT` by
itself.

## Cerulean-hosted deployments

| | Release | Main |
| --- | --- | --- |
| Sign-in origin | `https://nest.cerulean.works` (`nest.config.HOSTED_AUTH_URL`) | `https://main.nest.cerulean.works` (`nest.config.MAIN_AUTH_URL`). Before that, Main signed in at `https://auth.nest.cerulean.works`, now retired |
| Database | Its own (fresh) | Its own; holds every session, invitation and Project created at `auth.nest.cerulean.works` |
| Tailnet (plaintext gRPC inside the Tailnet) | `nest-controller-release.tail8e5ba1.ts.net:50051` | `nest-controller.tail8e5ba1.ts.net:50051` |
| Public gRPC (verified TLS) | `grpc.nest.cerulean.works:443` (the hosted profile) | `grpc.main.nest.cerulean.works:443`, replacing the earlier `grpc.staging.nest.cerulean.works`. On 2026-12-05 at 20:10 UTC an external probe off the Tailnet verified it with system roots (Let's Encrypt production certificate, ALPN `h2`, the public gRPC verifier 7/7), and `grpc.staging` no longer resolved (#118) |

These are the canonical targets the SDK knows, not a live check. Verify the
current DNS, certificate and route of a name before relying on it.

The SDK binds each origin's session to its own deployment's Controllers only
(`nest.config.HOSTED_DEPLOYMENTS`):

- A deployment's Tailnet name receives its own origin's session when
  `NEST_AUTH_URL` names that origin. A deployment's gateway receives it only over
  TLS.
- The other deployment's Controller is always refused, even with
  `NEST_HOSTED_SESSION_ADDRESS`. Example: a Release session refused for Main's
  node, or a Main session refused for Release's. The two databases cannot share
  sessions, so the call could only fail, after a credential had been sent.
- `NEST_HOSTED_SESSION_ADDRESS` names an unlisted address, such as a staging
  gateway, and works only over TLS.
- The hosted profile (`NEST_PROFILE=hosted`) is Release's gateway with Release's
  session only. A Main origin there is refused with a re-login hint.
- `nest.cerulean.works:50051` is retired. The bare domain is the public web
  origin, so the SDK and `NEST_CONSOLE_CONTROLLER_ADDRESS` refuse it.

| Client settings | Result |
| --- | --- |
| `NEST_AUTH_URL=https://nest.cerulean.works`, `NEST_CONTROLLER_ADDRESS=nest-controller-release.tail8e5ba1.ts.net:50051`, `NEST_CONTROLLER_TLS=false` | Release, private path (verified end to end) |
| `NEST_PROFILE=hosted`, or nothing once H09 switches the default | Release, public gateway |
| `NEST_AUTH_URL=https://main.nest.cerulean.works`, `NEST_CONTROLLER_ADDRESS=nest-controller.tail8e5ba1.ts.net:50051`, `NEST_CONTROLLER_TLS=false` | Main, private path |
| `NEST_AUTH_URL=https://main.nest.cerulean.works`, `NEST_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443`, `NEST_CONTROLLER_TLS=true` | Main, public gateway |
| Release's origin with Main's node or gateway, or Main's origin with Release's | Configuration error, before any credential is read |

### What users must know

- **Release users** sign in at `https://nest.cerulean.works`. That is the CLI's
  default, so they need no `NEST_AUTH_URL`.
- **Main developers** set `NEST_AUTH_URL=https://main.nest.cerulean.works` with
  Main's node or gateway, and sign in again there.
- **`auth.nest.cerulean.works` no longer signs anyone in.** Sessions, invitation
  links and bookmarks from it do not carry over; see
  [below](#retired-authnestceruleanworks).

## Operator checks for Release

Release already signs in at `https://nest.cerulean.works`. Before the a5 tag,
record evidence that:

1. The Google OAuth client lists `https://nest.cerulean.works/auth/google/callback`.
2. Dokploy routes the `nest.cerulean.works` Domain to Release's `controller`
   service, container port `8080`, with HTTPS. With a Cloudflare Tunnel, the
   public hostname points at Dokploy's Traefik, not at `controller:8080` (see
   [Run Main and Release side by side](multi-environment)).
3. Release's environment has
   `NEST_GOOGLE_REDIRECT_URL=https://nest.cerulean.works/auth/google/callback` and
   `NEST_PUBLIC_URL=https://nest.cerulean.works`, and **no**
   `NEST_AUTH_LEGACY_ORIGINS`.
4. `curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' https://nest.cerulean.works/`
   prints `303 https://nest.cerulean.works/console`.
5. Sign-in sets `__Host-` cookies for that host only.
6. With a current CLI and no `NEST_*` settings, `nest login` and
   `nest auth status --check` succeed.
7. A new invitation email links to
   `https://nest.cerulean.works/invitations/accept#token=...`.
8. The private path in the table above works.

**Never route `auth.nest.cerulean.works` to Release, and never list it in
Release's `NEST_AUTH_LEGACY_ORIGINS`.** Its sessions, invitations and CLI tokens
live in Main's database. On Release they would be refused or, worse, appear to
belong to different accounts.

## Retired: `auth.nest.cerulean.works`

`https://auth.nest.cerulean.works` was the first sign-in origin of Cerulean-hosted
Nest, and later the Main deployment's. On 2026-12-06 the maintainer **retired** it
instead of keeping it as a legacy origin of Main (#96, #118, #152). It is not
restored as a redirect, and it is never routed to Release. The earlier plan,
answering it on Main with `303` redirects and `410` refusals through
`NEST_AUTH_LEGACY_ORIGINS`, is superseded for this host.

What this means:

- **Sign in again.** Release users sign in at `https://nest.cerulean.works`, the
  CLI's default, so they need no `NEST_AUTH_URL`. Main developers sign in at
  `https://main.nest.cerulean.works`. Unset or change any
  `NEST_AUTH_URL=https://auth.nest.cerulean.works` left in a shell profile or
  `.env` file.
- **Nothing is moved.** Sessions, invitations and Projects created there stay in
  Main's database. They are never moved to Release. An old invitation link or
  bookmark on the retired host no longer opens; ask for a new invitation on the
  deployment you use.
- **Stored sessions stay bound.** The SDK still knows the retired origin
  (`nest.config.LEGACY_HOSTED_AUTH_URLS`) only so that a session stored for it is
  sent nowhere but Main's Controllers, and the hosted profile refuses it with a
  re-login hint. `nest login --url https://auth.nest.cerulean.works` prints a
  notice naming the current origins before it tries the retired host, which no
  longer completes a sign-in. Delete a leftover session with
  `uv run nest logout --url https://auth.nest.cerulean.works --local`.
- **Older CLIs and SDKs** (`v0.1.0a4` and earlier) default to the retired origin
  and cannot sign in there. Upgrade to the SDK your operator names.
- **Self-hosted Nest is unaffected.** `NEST_AUTH_LEGACY_ORIGINS` and the
  [same-deployment move](#move-a-deployments-own-origin-same-database) below stay
  supported for any deployment that keeps an earlier origin on purpose.

The operator records evidence that the retired host serves no sign-in and does
not reach Release. The 2026-12-05 public acceptance probe observed `404` from
the bare host; that is a historical observation, not a live check (#90).

## Shared Google OAuth client

Main and Release currently use **one** Google OAuth client. The maintainer accepted
this as a temporary choice on 2026-12-06; no OAuth registration or secret changes
with this documentation. What stays separate:

- **Callback URIs.** The client lists each deployment's own exact callback
  (`https://nest.cerulean.works/auth/google/callback` and
  `https://main.nest.cerulean.works/auth/google/callback`), and each Controller's
  `NEST_GOOGLE_REDIRECT_URL` names only its own. The retired host's callback has no
  listener and is a candidate for removal from the client.
- **Sessions and accounts.** Each deployment verifies the Google ID token itself
  and keeps its sessions, CLI tokens and accounts in its own database. Cookies are
  host-only. A Google sign-in at one origin creates no session at the other.

What is shared, and the risk the maintainer accepted:

- **One client secret.** Both deployments hold the same secret. Rotating it, or
  revoking it after a leak from either deployment, affects both at once, so a
  rotation is a coordinated change of both environments and a redeploy of both.
- **One consent screen and one client ID.** Google shows the same application name
  for both, and quotas, verification status and client-level settings apply to
  both. A user cannot tell the deployments apart from Google's consent screen;
  the origin in the address bar does that.
- **No authorization effect.** Signing in with the shared client grants nothing on
  either deployment: Project membership, Provider approval, Platform grants and
  execution authority are each deployment's own.

Separate clients per deployment remain the target; when that changes, it is an
operator change with its own rotation runbook.

## Move a deployment's own origin (same database)

Use this when one deployment, with one database, changes its sign-in origin from
`OLD` to `NEW`. Examples: Main moving to its own name, or a self-hosted Nest. It
does **not** apply between two deployments with different databases.

### What the listener does with `NEST_AUTH_LEGACY_ORIGINS`

| | Canonical origin (`NEST_GOOGLE_REDIRECT_URL`) | Legacy origin (`NEST_AUTH_LEGACY_ORIGINS`) |
| --- | --- | --- |
| `/`, `/console`, CLI approval page, invitation page, `GET /auth/google/login` | Served | `303` redirect to the same page on the canonical origin, `GET` only. The only query values passed on are a validated CLI code and `next=console` or `next=invitation`. An invitation token stays in the URL fragment, which the browser keeps |
| Google callback | Completes the sign-in | Never forwarded or completed: `410`, *Sign in again*. Only the one-time sign-in cookie is cleared |
| Browser session cookie on `/api/*` or `/auth/session` | Accepted | Refused: `410 {"error": "legacy_origin", "origin": ...}` |
| `POST /auth/session/refresh` | Rotates the session | Refused (`410`), and the legacy cookies are cleared, so a legacy browser session is never extended |
| `POST /auth/session/logout` | Revokes | Revokes, but only from a page on that legacy origin (`Origin` must match it exactly) |
| CLI JSON routes (`/auth/cli/*`), CI workload routes, bearer `/api/*` calls | Served | Served as before. `/auth/cli/start` returns an approval link on the origin the CLI called, and that link redirects to the canonical page |
| Other `Host` values (health checks, local proxies) | Unchanged | Not applicable |

The legacy behavior applies only to a request whose `Host` header names an origin
in `NEST_AUTH_LEGACY_ORIGINS`. An error in a legacy handler is answered once and
never falls through to the canonical routes. Without the setting, nothing changes
except that `GET /` redirects to `/console`.

Security properties that are unchanged:

- Cookies are host-only (`__Host-` session, `__Secure-` refresh scoped to
  `/auth/session`). There is no parent-domain cookie.
- CORS stays off. CSRF checks compare `Origin` with one exact origin. The CSP is
  `'self'`.
- Tokens never appear in a URL or in browser storage.
- Nothing migrates a session, cookie or stored CLI credential between origins.

### Sequence

1. **Register `NEW/auth/google/callback`** in the Google OAuth client. Keep
   `OLD/auth/google/callback` until step 6.
2. **Add a Dokploy Domain for `NEW`** on the same application's `controller`
   service, container port `8080`, HTTPS. Keep the `OLD` Domain on the same
   service. Traefik must keep the `Host` header (the default).
3. **Change the environment and redeploy:**

   ```bash
   NEST_GOOGLE_REDIRECT_URL=NEW/auth/google/callback
   NEST_PUBLIC_URL=NEW                        # invitation and email links
   NEST_AUTH_LEGACY_ORIGINS=OLD
   ```

   The setting takes up to four exact `https://` origins, comma-separated, with no
   path and no wildcard, and never the canonical origin.
4. **Verify on both origins:**
   - `curl ... OLD/console` returns a `303` to `NEW/console`, and
     `curl ... OLD/auth/session` returns `410`.
   - Sign-in at `NEW` works, with cookies for `NEW` only.
   - An old bookmark and an old invitation link land on `NEW`, and the
     invitation can be accepted after signing in there.
   - `nest login --url NEW` works. An older CLI on `OLD` gets a link that
     redirects to `NEW` and completes.
   - Signing out on either origin revokes that origin's session.
   - The deployment's private path works with `NEST_AUTH_URL=NEW`.
5. **Tell users to sign in again** at `NEW` and to change `NEST_AUTH_URL`.
6. **Retire `OLD`** after the agreed compatibility window:
   - unset `NEST_AUTH_LEGACY_ORIGINS` and redeploy;
   - remove the `OLD` Domain;
   - remove the old redirect URI.

   Revoke leftover sessions early with `nest-db sessions revoke` if required.

For Cerulean's Main, the SDK binds both `main.nest.cerulean.works` and the retired
`auth.nest.cerulean.works` to Main's Controllers. Main did **not** use this
sequence: its earlier origin was retired instead (see
[above](#retired-authnestceruleanworks)).

### Rollback

Before step 6, set `NEST_GOOGLE_REDIRECT_URL` and `NEST_PUBLIC_URL` back to `OLD`,
and unset `NEST_AUTH_LEGACY_ORIGINS` (or list `NEW` there instead), then redeploy.
Both redirect URIs and both Domains still exist, so no provider or DNS change is
needed.

- Sessions created at `NEW` are not moved back. Users sign in again at `OLD`.
- Nothing in the database depends on the origin, so a rollback needs no
  migration. Migration `0022` (hosted pilot visibility) can stay applied.

## Hosted pilot visibility

While `NEST_CONSOLE_HOSTED_PROFILE=pilot`, the Console's *Connect* page
(`GET /api/connect`) offers the hosted gateway profile (`NEST_PROFILE=hosted`)
only to Users an operator approved, and only on the canonical hosted origin. It is
checked on every request, with no cache:

```bash
nest-db pilot approve --user-id UUID --operator NAME --reason TEXT
nest-db pilot revoke  --user-id UUID --operator NAME --reason TEXT
nest-db pilot list    [--status approved|revoked]
```

Find a User ID with `nest-db admin find-user --email ADDRESS`.

- **Default deny.** A User with no approval, a revoked approval or a disabled
  account sees no hosted profile. If the database cannot answer, the profile is
  not offered.
- **Audited.** Every approval and revocation is recorded in the security audit
  log (`hosted_pilot.access.granted` / `hosted_pilot.access.revoked`) with the
  operator, the reason and the PostgreSQL role. Records are never deleted.
- **Visibility only.** An approval grants no Project, Platform, Slurm account,
  Provider approval or execution authority. The Controller and its gateway
  authorize every call exactly as without it, so an unapproved user who sets
  `NEST_PROFILE=hosted` by hand gains nothing they were not already authorized
  for.
- **Not activation.** With `NEST_CONSOLE_HOSTED_PROFILE=off`, no one is shown
  the profile, approved or not. After the H09 sign-off switches
  `HOSTED_PROFILE_DEFAULT` on, the hosted profile is the SDK's default and needs
  no setting. The Console then shows it to every signed-in user, and per-User
  approval no longer applies.
- Private profiles (`NEST_CONSOLE_CONTROLLER_ADDRESS`) are shown as before,
  whatever the approval.

## Self-hosted deployments

A self-hosted Nest keeps one same-origin listener. Set `NEST_GOOGLE_REDIRECT_URL`
to your origin, and `NEST_AUTH_URL` (or `nest login --url`) on clients. To move to
a new origin, follow the same sequence with your own hostnames. Cerulean-hosted
sessions are never sent to a self-hosted Controller. A self-hosted session is sent
only to the Controller you configure: the SDK does not check where a self-hosted
origin's session goes, so do not point `NEST_CONTROLLER_ADDRESS` at a Controller
you do not trust with it.
