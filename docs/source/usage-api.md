# Read GPU usage from a service

A service, such as a showback or billing dashboard, reads Nest's GPU-hours through
the **Usage API** with a **personal API token**. A token belongs to one person and
reads only what that person can see in the Console at the time of each request
(see [See GPU usage](gpu-usage)), often less: it is limited further to the scopes
and Projects chosen when it was made. Nest has no separate service account for
this.

## Make a token

In the Console, open the account menu (your name, bottom left) and choose **API
tokens**, then **New token**:

- **Name.** What uses it, so you can tell tokens apart later.
- **Projects.** The Projects it may read, or *All your Projects*, which also
  covers Projects you join later. Nothing is the default: you choose.
- **Also.** *Names and emails of people you can see* adds the
  `users.read_identity` scope. A platform administrator can also add *Every
  Project's usage* (`admin.usage.read`).
- **Expires after.** 7, 30 or 90 days, or one year. Every token expires; one with
  `admin.usage.read` lasts 90 days at most.

The token is shown once, when it is made. Nest keeps only a salted hash of it, so
it can't be shown again: copy it into the service's secret store then. A token
looks like `nest_pat_<id>_<secret>`; the list shows its first characters
(`nest_pat_1a2b3c4d…`) so you can tell which one a service holds.

**Rotate** gives a token a new value with the same access. The old value stops
at once or, so the service can switch first, after an hour, a day or 7 days.
**Revoke** stops it from the next request. The list shows when each token was
last used (to the minute).

A token can't sign in to the Console, make or change tokens, or call any other
Nest route or the Controller: it is refused there (`403`, `reason` `api_token`).
Tokens are made, rotated and revoked only in a browser session.

## What a token can read

Each request is checked against the token's owner **as they are at that moment**,
so the token never reads more than its owner could, and it loses access as soon as
they do:

| Scope | Reads |
| --- | --- |
| `usage.read` (always) | The GPU-hours of the token's Projects in which its owner has a role now: each Project's total; each member's figure in Projects the owner is Owner or Admin of; only the owner's own figure in Projects they are a Member or Viewer of. People who have left a Project are grouped as `former`, with no ID. When only one former member exists, the `former` row is that person's usage. |
| `users.read_identity` | Also `display_name` and `email` of the people the owner may see: in Projects they are Owner or Admin of, current members (as the members listing shows them, [#447](console#last-sign-in-and-last-active)); themselves; everyone for an `admin.usage.read` token |
| `admin.usage.read` | Every User's and Project's figures, as **Platform → Usage** shows them, within the token's Projects (or every Project with *All*), **while the owner is an active platform administrator**. Otherwise the token reads as an ordinary `usage.read` token |

A Project the token may not read, whether it exists or not, is `404 not_found`.
Support access to a Project is not used by a token.

When the owner is disabled, deleted, or all their sessions are revoked
(`nest-db sessions revoke --user-id`), their tokens are revoked too. A platform administrator can see
and revoke anyone's tokens, never their values: **Platform → All API tokens**, or the
*API tokens* section of a user's page.

## Call the API

```bash
curl -fsS -H "Authorization: Bearer $NEST_USAGE_TOKEN" \
  "https://nest.example.com/api/v1/usage?from=2026-11-01&to=2026-12-01&group_by=project,gpu_type"
```

Send the token in the `Authorization: Bearer` header only, from a server. The API
sends no CORS headers, and a request with a browser's `Origin` or
`Sec-Fetch-Site` header is refused (`403`, `reason` `cross_origin`), so a token
never belongs in a web page. A browser session is refused on `/api/v1`
(`403`, `reason` `token_only`).

The OpenAPI 3.1 document for this API is `docs/source/usage-api.openapi.json` in
the Nest repository, at the same revision as the server; the test suite keeps the
two in step.

### Query

| Parameter | Meaning |
| --- | --- |
| `from`, `to` | The range, as on `/api/usage`: dates (midnight UTC) or ISO 8601 times with an offset. `to` is exclusive and defaults to now, `from` to 30 days before `to`; at most 731 days |
| `group_by` | Any of `user`, `project`, `platform`, `gpu_type`, and one of `day` or `month`, comma-separated. None gives one row, the total |
| `project_id`, `user_id`, `platform`, `gpu_type` | Filters, repeated or comma-separated (at most 200 each). `platform` takes the Platform's ID or slug. `user_id` matches only people whose own rows the token may read; someone who has left a Project answers as an unknown ID does |
| `limit` | Rows per page, 1 to 1000 (default 500) |
| `cursor` | The previous page's `next_cursor`. It holds the query and the range, so send the same query with it |

The figures follow [What is counted](gpu-usage#what-is-counted): each attempt's
allocation is clipped to the range (and to each `day` or `month`, in UTC), a job
with GPUs of several types is split by type, and GPUs without a known type count
under `unknown`.

**Each page is one database snapshot,** read at its `as_of`; the next page is read
afresh. A cursor pins the query and the range, not the moment, so the pages of one
pull can come from slightly different moments, and a group that first appears
between two reads can fall before the cursor and be missed in that pull. Where
totals must agree to the attempt, read the range in one page (up to 1000 rows), or
pull again when the pages' `as_of` differ.

### Answer

```json
{
  "api_version": "v1",
  "as_of": "2026-12-21T10:00:00+00:00",
  "from": "2026-11-01T00:00:00+00:00",
  "to": "2026-12-01T00:00:00+00:00",
  "group_by": ["project", "gpu_type"],
  "rows": [
    {
      "project_id": "8f1d0c5e-…",
      "gpu_type": "h100",
      "gpu_hours": 812.5,
      "gpu_seconds": 2925000,
      "attempts_counted": 41,
      "attempts_running": 0,
      "attempts_pending": 0,
      "attempts_unavailable": 0,
      "attempts_incomplete": 0
    }
  ],
  "next_cursor": null
}
```

Each row holds its groups' keys and the figures. With `user`: `owner_kind`
(`user`, `former` or `service`), `user_id`, `service_principal_id`, and with
`users.read_identity`, `display_name` and `email` where the owner may see them.
With `platform`: `{"id", "slug", "gpu"}`, where `gpu` is `none` for a CPU-only Platform; that row's `gpu_hours` and `gpu_seconds` are `null` (not applicable), not `0`. With `day` or `month`: `period`, the first day.
The `attempts_*` counts other than `attempts_counted` are the attempts the
figure leaves out ([Not counted yet](gpu-usage#not-counted-yet)); they have no
GPU type, so with `gpu_type` they are in a row whose `gpu_type` is `null`. Rows
sort by their keys, and `next_cursor` is `null` on the last page.

Each row also carries the **CPU-hours** beside the GPU-hours ([CPU-hours](gpu-usage#cpu-hours)):
`cpu_hours`, `cpu_seconds`, `cpu_attempts` (attempts that added time) and the
attempts left out of them, `cpu_attempts_running`, `cpu_attempts_pending`,
`cpu_attempts_unavailable` and `cpu_attempts_incomplete`. They count every
recorded attempt, with or without GPUs. The CPU-hours are neither grouped nor
filtered by GPU type: on every row of a query that has `gpu_type` in its
`group_by` or a `gpu_type` filter, the seven `cpu_*` fields are `null`, not `0`.
On a CPU-only Platform they are the figure to read; that row's GPU figures are
`null`.

### Refusals

| Status | `error` | When |
| --- | --- | --- |
| `400` | `invalid_request` | A parameter is unknown, repeated where it can't be, or not valid; a cursor from another query |
| `401` | `unauthenticated` | No token, or one that is malformed, wrong, expired or revoked, or whose owner is no longer active. The answer never says which |
| `403` | `forbidden` | `reason` `cross_origin` (sent by a browser), `token_only` (a session on `/api/v1`), `api_token` (a token on any other route) |
| `404` | `not_found` | A `project_id` the token may not read |
| `405` | | Anything but `GET` (with `Allow: GET`) |
| `429` | `rate_limited` | More than 60 requests a minute for one token, counted only once the token is checked; or, for a request whose token fails the check, more than 300 failed checks a minute from its address. Wait `Retry-After` seconds |

## Audit

Making, rotating and revoking a token, and granting `admin.usage.read`, are
recorded in the security audit log (`api_token.create`, `api_token.rotate`,
`api_token.revoke`), as is an administrator listing tokens (`api_token.list`).
Each call a valid token makes is recorded as `api.usage.read` with the token's
ID, its owner, `via: token` and the query's shape (grouping, range, how many
filters, page), and whether it read as an administrator or with names. A refused
call is recorded too, with its reason (`not_found`, `invalid_request`,
`method_not_allowed`, `rate_limited`, `api_token`) and never the query's text. No token value, hash, name,
address or figure is written to the audit log or to logs.
