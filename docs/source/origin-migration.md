# Move the sign-in origin

Cerulean-hosted Nest now uses one canonical origin, `https://nest.cerulean.works`,
for the Web Console, browser sign-in, CLI approval, invitation links and
`nest login`. Its earlier origin, `https://auth.nest.cerulean.works`, is kept only
for compatibility. SDK calls still go to `grpc.nest.cerulean.works:443` over
verified TLS. This page is the operator sequence for that move, or for moving
any self-hosted Nest to a new sign-in origin.

The move is environment-first. The image needs no change: the auth listener
serves whichever origin `NEST_GOOGLE_REDIRECT_URL` names. Nothing here changes
DNS, the Google OAuth client, a deployment or `HOSTED_PROFILE_DEFAULT` by itself.
Each of those is an operator step below.

## What changes and what does not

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
in `NEST_AUTH_LEGACY_ORIGINS`. Without that setting, nothing changes except that
`GET /` now redirects to `/console`.

Security properties that are unchanged:

- Cookies are host-only (`__Host-` session, `__Secure-` refresh scoped to
  `/auth/session`). There is no parent-domain cookie, so a browser session never
  crosses from one origin to the other.
- CORS stays off. CSRF checks compare `Origin` with one exact origin. The CSP is
  `'self'`.
- Tokens never appear in a URL or in browser storage.
- Redirects go only to this listener's own routes on the exact canonical origin.
- Nothing migrates a session, cookie or stored CLI credential from one origin to
  another. A user who signed in at the legacy origin signs in again at the
  canonical one.

### Clients

- **Current CLI and SDK** default to `https://nest.cerulean.works`
  (`nest.config.HOSTED_AUTH_URL`). A session stored for the legacy origin is not
  used for it: run `nest login` again. `nest login` with
  `NEST_AUTH_URL=https://auth.nest.cerulean.works` still works, prints where
  sign-in moved, and stores that origin's own session. The legacy origin's session
  is a hosted credential (`nest.config.LEGACY_HOSTED_AUTH_URLS`). It is bound like
  the canonical one: never sent to a custom Controller, and sent only to the
  Tailnet name or to an address also named in `NEST_HOSTED_SESSION_ADDRESS` over
  TLS. The hosted profile (`NEST_PROFILE=hosted`) refuses it and asks you to run
  `nest login` again.
- **Older CLIs and SDKs** (`v0.1.0a4` and earlier) still name
  `auth.nest.cerulean.works`. While it is listed as a legacy origin, they keep
  signing in (the approval link redirects to the canonical page), refreshing and
  signing out, and their sessions keep working against the Tailnet Controller.
  When the legacy origin is removed, they must upgrade, or set
  `NEST_AUTH_URL=https://nest.cerulean.works`, and sign in again.
- **`nest.cerulean.works:50051` is retired.** The bare domain is now the public
  web origin, so plaintext gRPC to it could leave the Tailnet. The SDK and the
  Console's `NEST_CONSOLE_CONTROLLER_ADDRESS` refuse it with a configuration
  error and never send it a session. Internal and operator access uses the
  Tailnet MagicDNS name, `nest-controller.tail8e5ba1.ts.net:50051`, with
  `NEST_AUTH_URL` set. Hosted users use the public gateway.

## Operator sequence

Run it on staging first, then production. Every step is reversible until you
remove the legacy origin.

1. **Register the new callback in Google, and keep the old one.** In the Google
   Cloud OAuth client, add the authorized redirect URI
   `https://nest.cerulean.works/auth/google/callback`. Keep
   `https://auth.nest.cerulean.works/auth/google/callback` registered until step 7.
2. **Add the HTTPS domain to the Controller.** In Dokploy, add a Domain for
   `nest.cerulean.works` on the `controller` service, container port `8080`, with
   HTTPS. Keep the existing `auth.nest.cerulean.works` Domain on the same service
   of the same application. Both hosts must reach the same Controller and
   database: a legacy session or CLI token is valid only where it was issued.
   Traefik must pass the `Host` header through unchanged (the default). With a
   Cloudflare Tunnel, point the public hostname at Dokploy's Traefik, not at
   `controller:8080` (see [Run Main and Release side by side](multi-environment)).
   Do not route `grpc.nest.cerulean.works` or raw `:50051` through this Domain.
3. **Change the environment and redeploy:**

   ```bash
   NEST_GOOGLE_REDIRECT_URL=https://nest.cerulean.works/auth/google/callback
   NEST_PUBLIC_URL=https://nest.cerulean.works         # invitation and email links
   NEST_AUTH_LEGACY_ORIGINS=https://auth.nest.cerulean.works
   ```

   `NEST_AUTH_LEGACY_ORIGINS` takes up to four exact `https://` origins,
   comma-separated, with no path and no wildcard. It must not list the canonical
   origin. Keep `NEST_CONSOLE_HOSTED_PROFILE` as it was (`off` until H09 or an
   approved pilot), and keep the SDK's `HOSTED_PROFILE_DEFAULT=False`.
4. **Verify on both origins.** Use a fresh browser profile and a clean terminal:

   ```bash
   curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' https://nest.cerulean.works/
   # 303 https://nest.cerulean.works/console
   curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' https://auth.nest.cerulean.works/console
   # 303 https://nest.cerulean.works/console
   curl -sS -o /dev/null -w '%{http_code}\n' https://auth.nest.cerulean.works/auth/session
   # 410
   ```

   Then check, and record the evidence:

   - Google sign-in at `https://nest.cerulean.works/console` sets `__Host-`
     cookies for that host only. Developer tools show no cookie for the parent
     domain.
   - An old bookmark and an old invitation link on the legacy host land on the
     canonical page. The invitation can be reviewed and accepted after signing
     in there.
   - With a current CLI and no `NEST_*` settings, `nest login` prints
     `https://nest.cerulean.works/auth/cli/approve?...`, approval works, and
     `nest auth status --check` succeeds.
   - With an older CLI (or `NEST_AUTH_URL=https://auth.nest.cerulean.works`),
     `nest login` prints a legacy link that redirects to the canonical approval
     page and completes.
   - A new invitation email links to `https://nest.cerulean.works/invitations/accept#token=...`.
   - Signing out on either origin revokes that origin's session.
   - The private Mode A path still works:
     `NEST_AUTH_URL=https://nest.cerulean.works`,
     `NEST_CONTROLLER_ADDRESS=nest-controller.tail8e5ba1.ts.net:50051`,
     `NEST_CONTROLLER_TLS=false`.
5. **Tell users to sign in again** at `https://nest.cerulean.works`. They should
   remove a leftover `export NEST_AUTH_URL=https://auth.nest.cerulean.works`, or
   change it to the new origin. The Console's *Connect* page no longer shows an
   `NEST_AUTH_URL` line for the hosted origin, because the CLI already defaults to
   it.
6. **Pilot visibility (optional, gated).** To offer the hosted gateway to named
   pilot users before H09, set `NEST_CONSOLE_HOSTED_PROFILE=pilot` and approve
   each User. Users without an approval see no hosted profile (see
   [Hosted pilot visibility](#hosted-pilot-visibility)).
7. **Retire the legacy origin**, only after the agreed compatibility window and
   when older clients have upgraded:
   - unset `NEST_AUTH_LEGACY_ORIGINS` and redeploy;
   - remove the `auth.nest.cerulean.works` Domain;
   - remove the old Google redirect URI.

   Sessions issued there stop being renewable once their clients can no longer
   reach that origin. Revoke them early with `nest-db sessions revoke` if
   required.

### Rollback

Before step 7, set `NEST_GOOGLE_REDIRECT_URL` and `NEST_PUBLIC_URL` back to
`https://auth.nest.cerulean.works` and unset `NEST_AUTH_LEGACY_ORIGINS`, or list
`https://nest.cerulean.works` there instead, then redeploy. Both Google redirect
URIs and both Domains still exist, so no provider or DNS change is needed.

- Sessions created at the new origin are not moved back. Those users sign in
  again at the old origin.
- Current SDKs default to the new origin. Users of the rollback state set
  `NEST_AUTH_URL=https://auth.nest.cerulean.works` explicitly. That session is
  still bound to hosted Controllers.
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
a new origin, follow the same sequence with your own hostnames. A self-hosted
Nest's sessions are never sent to Cerulean-hosted Controllers, and the reverse
is also true.
