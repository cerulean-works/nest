# Sign in from the command line

The Nest command line signs in by asking you to approve it in a browser where you
are signed in to Nest with Google. No password, token or code is typed into the
terminal or passed as an argument. The flow follows the OAuth 2.0 device
authorization grant ([RFC 8628](https://www.rfc-editor.org/rfc/rfc8628)), so it
also works on a login node or over SSH, where no browser runs.

`nest login` is optional. A command that needs a Nest session, such as
`nest platforms list`, signs you in the same way the first time it needs to,
through [`login.ensure_session`]. So does `.remote()` when a sign-in origin
applies to its Controller (the hosted Controller, or any Controller with
`NEST_AUTH_URL` set), the Controller requires a session, and the program runs in
an interactive terminal; in a batch job or without a terminal it raises
`AuthenticationRequiredError` instead, so sign in with `nest login` first.

Remote calls run in `NEST_PROJECT_ID` when it is set; otherwise the SDK chooses
among the Projects you may run in, and `nest projects list|current|use|forget`
manages that choice (see [Choose the Project your calls run in](project-selection)).
Likewise, `nest partitions list|current|use|forget` chooses the Slurm partition
calls run on, per HPC Platform (see [Select a Slurm partition](partitions)), and
`nest gpu-types list|current|use|forget` the GPU type they require (see
[Explicit GPU types](gpu-types)). `nest limits` shows your Project's usage limits
and what its live Runs hold (see
[Read the limits and current use](admission-limits#read-the-limits-and-current-use)).

A Nest session identifies you to Nest only. It is **not** an NCHC SSH password,
one-time code (MFA) or key, Nest never sends it to an HPC login node, and the
approval page never asks for HPC credentials. Configure HPC access separately (see
[Deploy a Slurm Controller](deploy)).

## Sign in

For Cerulean-hosted Nest, `nest login` needs no setting:

```bash
nest login
```

```text
Signing in to Cerulean-hosted Nest at https://nest.cerulean.works (set NEST_AUTH_URL or pass --url for another Nest).
To sign in to Nest, open this link in a browser:

    https://nest.cerulean.works/auth/cli/approve?code=BCDF-GHJK

and check that it shows the code BCDF-GHJK.
Nest will never ask for your NCHC password or one-time code there.
Waiting for approval...
```

`.remote()` is different: it applies the hosted sign-in on its own only for the
hosted gateway (the default from `v0.1.0a5`, or `NEST_PROFILE=hosted`), which is the path of the
[Quickstart](quickstart). Users who reach the hosted Controller over its private
Tailnet set `NEST_AUTH_URL=https://nest.cerulean.works` so their calls carry the
session (see [Private Tailnet path](hosted-connection#private-tailnet-path)). With
it set, `nest login` prints no *Signing in to Cerulean-hosted Nest* line.

For a self-hosted Nest, name its origin; every `nest` command, and `.remote()`,
then uses it:

```bash
export NEST_AUTH_URL=https://nest.example.com   # or: nest login --url https://nest.example.com
nest login
```

`--url` wins over `NEST_AUTH_URL`, which wins over the hosted default; see
[Sign-in origin](configuration#sign-in-origin). When `NEST_CONTROLLER_ADDRESS`
names a Controller other than the hosted one and no origin is named, `nest login`
warns that this Controller will not receive the hosted session.

Open the link on any device. If that browser is not signed in to Nest yet, it
signs in with Google first and comes back to the approval. Check that the page
shows the same code as your terminal and the client it names, then choose
**Approve**. The terminal prints `Signed in to Nest.`

On a desktop with a graphical browser, `nest login` opens the link for you;
`--no-browser` only prints it. On a server without `DISPLAY`, it never starts a
text-mode browser in your terminal.

Approve only a sign-in you started yourself, just now. Someone who sends you a
link to approve is asking for access to your Nest account.

## One account per sign-in origin

The CLI keeps **one** session per sign-in origin in a single credentials file
(`NEST_CLI_CREDENTIALS_FILE`; by default `~/.config/nest/credentials.json`, or
`$XDG_CONFIG_HOME/nest/credentials.json` when `XDG_CONFIG_HOME` is set). A second
`nest login` to the same origin, from any terminal, replaces the account that was
signed in there, and every other terminal that uses the same file then runs as the
new account, without any message there. When the new sign-in is a different account,
`nest login` prints `Replaced the session for user <previous user ID> on <origin>.`

To use a second account at the same time, give that terminal its own credentials
file (an absolute path) or its own absolute `XDG_CONFIG_HOME` (a relative one is ignored, and the terminal
keeps using the shared file; this also moves `preferences.json`), before you sign in:

macOS, Linux and WSL (bash):

```bash
export NEST_CLI_CREDENTIALS_FILE="$HOME/.config/nest/second-account.json"
nest login
```

Windows (PowerShell):

```powershell
$env:NEST_CLI_CREDENTIALS_FILE = "$HOME\.config\nest\second-account.json"
nest login
```

Check `nest auth status` before you act on a shared machine, to see which account
the terminal is using.

## Sign in from Python

```python
from nest.login import ensure_session

session = ensure_session()  # stored session, refreshed, or a new browser approval
headers = {"Authorization": f"Bearer {session.access_token}"}
```

`ensure_session(interactive=False)` raises [`login.NotSignedInError`] instead of
starting a sign-in, for non-interactive jobs.

## Inspect and clear the session

```bash
nest auth status           # who is signed in, the scope and the expiries
nest auth status --check   # also ask Nest whether the session is still accepted
nest logout                # revoke the session at Nest and delete it here
nest logout --local        # only delete it here
```

`nest auth status` never prints a token. `nest logout` deletes the local session
even when Nest cannot be reached or doesn't confirm it, and says so with the HTTP status
of the answer (on Windows, see also
[Several commands at once](#several-commands-at-once)). Signing in again with `nest login`
revokes the previous session (see
[One account per sign-in origin](#one-account-per-sign-in-origin)).

Exit status: 0 on success, 1 when not signed in or the sign-in was denied or
expired, 2 for invalid configuration, 3 when Nest is unreachable or gave no usable answer.

## Sessions

A CLI session is a session family like a [browser session](authentication#browser-sessions),
with the same lifetimes: a short-lived access token (`NEST_AUTH_ACCESS_TOKEN_TTL`,
15 minutes by default), a refresh secret rotated on every use, with reuse detection
(`NEST_AUTH_REFRESH_TTL`, 30 days), and an end however often it is refreshed
(`NEST_AUTH_SESSION_MAX_LIFETIME`, 30 days). The CLI refreshes it automatically.

Only Nest's own, complete refusal (`401` with the JSON `{"error": "unauthenticated"}`)
removes the stored login. Any other answer to a refresh, such as a rate limit or a proxy's
`404` while Nest is being upgraded, keeps it: the command goes on while its access token is
still valid, and otherwise fails with exit status 3, the HTTP status and when to try again.
It doesn't repeat the refresh by itself, because the refresh secret may already be used.

A redirect counts as such an answer too, because requests that carry credentials don't
follow redirects. If a command says that the Nest address answered with a redirect, check
the configured address (`NEST_AUTH_URL`).

A refresh can also end without a complete answer from Nest: after a timeout, a dropped
connection, or an answer from something else, such as a proxy's `502` or `504`. The stored
login stays, but if Nest did renew it, the next refresh sends a used secret. Nest then ends
the login and records it as reuse (`refresh_reuse`), although nobody stole it: run
`nest login`.

- **No complete answer** (a timeout, a dropped connection, an answer that breaks off, a
  redirect): the same command or program never sends that secret again. It goes on while its
  access token is valid, then fails with exit status 3 and asks you to run it again.
- **A complete answer from something else** (such as `404`, `429` or `502`), or no
  connection at all: the same program can try again once its access token has expired.

### When a login ends

A login has a fixed end, 30 days after you sign in unless your operator chose another
time. Using Nest doesn't extend it; `nest login` starts a new one. `nest auth status`
shows the end in your local time:

```text
  login ends:    2027-01-26 14:39+08:00 (in 29 days); using Nest doesn't extend it
```

If your operator set a shorter `NEST_AUTH_REFRESH_TTL`, a login you don't use ends
earlier, and `nest auth status` shows that time too (`if unused`).

From 3 days before the end, commands that use the login print one line to standard
error, at most once in 24 hours for each sign-in origin:

```text
Your Nest login ends in 2 days. Run nest login to sign in again.
```

- It never appears on standard output, with `--json`, or when a
  [CI service identity](workload-identity) is configured, and it never changes the
  exit status. The SDK doesn't print it.
- `nest login`, `nest logout` and `nest auth status` don't print it, nor does a command
  that failed because the login is no longer accepted: its error says to sign in again.
- A login that lasts 3 days or less in total is always this close to its end, so the
  line appears daily from the start.
- The time of the last warning is kept beside the credentials file, in
  `<credentials file>.notices.json` (mode `0600`, no secret). You can delete it. If it
  can't be written, the warning isn't shown. Commands take turns to change it under a
  lock on `<credentials file>.notices.json.lock`, an empty file.

- **Scoped.** A CLI session carries the scopes it was approved for, shown on the
  approval page: `jobs:run` (run and manage jobs in your Projects) and
  `projects:read` (see your Projects and their members). A CLI token is accepted
  only by the CLI routes, the Projects API and the Controller's gRPC service (see
  [Authenticated execution](security#authenticated-execution)), never as a browser
  session cookie, and a browser session is never accepted as a CLI token.
- **Stored privately, per Nest.** Sessions are kept in `NEST_CLI_CREDENTIALS_FILE`
  (default `~/.config/nest/credentials.json`), one per sign-in origin, written
  atomically with mode `0600` in a `0700` directory. Signing in to or out of one
  Nest leaves the others' sessions alone, and a session is sent only to the origin
  that issued it. A file that other users can read is refused. Concurrent
  Nest commands refresh one at a time under a lock, so they never trip reuse
  detection (see [Several commands at once](#several-commands-at-once)).
- **Revocable.** `nest logout`, `nest-db sessions revoke`, and disabling the User
  end it at once (see [Revoke sessions](authentication#revoke-sessions)).

### Several commands at once

Commands and programs that share a credentials file take turns to refresh the login,
under a lock on `<credentials file>.lock`, an empty file beside it. The lock ends with
the program that holds it, so a killed command never blocks the next one. On Linux and
macOS a command waits for its turn as long as it takes.

A system without file locks never refreshes: when the access token expires, commands ask
you to run `nest login`.

Windows differs in two ways. A command waits at most 120 seconds for its turn, and the
file can't be replaced while another program (a virus scanner, a backup, an editor) has
it open, which a command retries for up to 10 seconds. When that time is over:

- **No turn:** a command whose access token is still valid goes on with it. Otherwise it
  fails with exit status 1 and sends no refresh, so the login stays valid: try again, or
  end the other command.
- **The file can't be replaced after a refresh:** the renewed login stays in a second
  file, `<credentials file>.next-<session ID>` (see below), and later commands use it.
- **`nest login`** ends the new login again and fails with exit status 1.
- **`nest logout`** still ends the login at Nest and says that the ended login is still in
  the file. With `--local`, or when Nest can't be reached or refuses to answer, it
  changes nothing, names the files that hold the login, and exits with status 1.

#### The second file

`<credentials file>.next-<session ID>` holds a login that was renewed while the
credentials file couldn't be replaced. That is mostly a program that has it open on
Windows, but any failed write counts, on every system. The ID is that of the session it
replaces. Nest writes it as soon as the first try fails, and only then waits for the
credentials file, so stopping a command that waits loses nothing. If the file stays open
during several refreshes, there is one such file for each of them, and every command uses
the newest. The next command that can replace the credentials file moves the login there
and deletes them, so normally there are none.

- **It holds a secret**, with the same protection as the credentials file. Treat it the
  same way when you copy, back up or delete credentials: a copy of the credentials file
  without it holds a used secret, and using that ends the login.
- `nest login` and `nest logout` delete these files. If one can't be deleted, they name it.
- If one is empty or damaged, commands stop refreshing and ask you to run `nest login`,
  which repairs it.
- **Older versions of Nest don't know these files.** While one exists, an older version
  that uses the same credentials file can send the used secret, which ends the login.
- If the second file can't be written either (for example on a full disk), the command
  goes on and says at its end, on standard error and also with `--json`, that the login
  couldn't be saved and that the next command may need a new sign-in. The SDK logs a
  warning on the `nest.login` logger instead. Nest then leaves an empty second file, so
  later commands ask for `nest login` and don't send the used secret. If not even that
  is possible, the next command sends it, which ends the login.
- **A command killed at the wrong moment** can still lose the renewed login, on every
  system: while its refresh request is under way, or in the short moment between Nest's
  answer and the first write. Ctrl-C while the request is under way loses it in the same
  way. The next command then sends the used secret, which ends the login: run
  `nest login`. Once the headers of Nest's answer have arrived, Ctrl-C takes effect only
  after the answer is read and the login is saved. If the answer stalls there, that is
  when 30 seconds have passed without any data.

#### Unfinished files

Nest writes each of these files under a temporary name first, `.<credentials file
name>.tmp-` and eight random characters, in the same directory. A command that is killed
while it writes or waits leaves that file, which can hold a secret but is never used. The
next command that gets the lock deletes it. If `nest logout` can't delete it, it names it.

Nest deletes only regular files of your own with exactly such a name, for the credentials
file in use, and none on a system without file locks. Versions before this one named them
`.credentials-` and eight characters, whatever the credentials file. Nest leaves those
alone, because they could belong to another credentials file in the same directory:
delete them yourself while no Nest command runs.

## How it works

```text
CLI                               Nest auth listener                   Browser
 | POST /auth/cli/start              |                                    |
 |---------------------------------->| store request: hash of device code |
 | device_code, user_code, link      |   and of user code, 10 minutes     |
 |<----------------------------------|                                    |
 |  shows link and user code ------------------------------------------->|
 |                                   |  GET /auth/cli/approve?code=...    |
 |                                   |<-----------------------------------|
 |                                   |  (signs in with Google if needed)  |
 |                                   |  page: code, client, scopes        |
 |                                   |----------------------------------->|
 |                                   |  POST approve (Origin, CSRF token) |
 |                                   |<-----------------------------------|
 | POST /auth/cli/token device_code  |                                    |
 |---------------------------------->| create CLI session, consume request|
 | access_token, refresh_token       |                                    |
 |<----------------------------------|                                    |
```

1. **Start.** `POST /auth/cli/start` with `{"scope": ..., "client_name": ...}`
   returns a secret device code, a user code such as `BCDF-GHJK` (8 letters, no
   vowels), the approval link, `expires_in` (600 seconds) and the polling
   `interval`. Only SHA-256 digests of both codes are stored, in
   `cli_login_requests`. At most 10,000 requests wait for a decision at once; a
   further one replaces the oldest of them, whose CLI is then told
   `invalid_grant`. An approved or denied request is never replaced.
   Expired requests are deleted when another one starts, and by a clean-up that runs
   every minute. A Controller stores one request at a time: up to 20 more wait for
   their turn, for at most 5 seconds. Any other gets `503` with the error `busy`
   and can be sent again.
2. **Approve.** `GET /auth/cli/approve?code=...` needs a browser session; without
   one it sends the browser to Google sign-in, which returns to this approval. The
   page shows the code, the client name the CLI reported (escaped, and labelled as
   reported, never trusted) and the scopes. The form posts back with a CSRF token
   bound to the browser's access token and this request, and the post is refused
   without the browser's same-site `Origin`. The decision re-checks the browser
   session in its own transaction, under the same locks as logout and revocation,
   so a session that ended a moment earlier approves nothing. A request is approved
   or denied once.
3. **Redeem.** The CLI polls `POST /auth/cli/token` with `{"device_code": ...}`.
   The answer is `400` with the RFC 8628 `error` `authorization_pending`,
   `slow_down` (polled too fast), `access_denied`, `expired_token`, or
   `invalid_grant` (unknown or already used), until approval. Then, in one
   transaction, Nest creates the CLI session with the approved scope and consumes
   the request, so a device code yields at most one session. A User disabled after
   approving gets none.
4. **Use.** The CLI sends `Authorization: Bearer <access token>`.
   `GET /auth/cli/session` describes the session; `POST /auth/cli/refresh` with
   `{"refresh_token": ...}` rotates it; `POST /auth/cli/logout` revokes it.

The CLI's JSON routes take secrets only in the body or the `Authorization` header,
never in a URL, and refuse any request carrying `Origin` or `Sec-Fetch-Site`, so no
web page can drive them. Request bodies are limited to 4 KiB. Log lines name
request, session and User IDs only, never a code or token.

## Configure

The Controller serves CLI sign-in whenever [Google sign-in](authentication) is
enabled; there is nothing more to set. Forward `/auth/cli/` from the reverse proxy
to `NEST_AUTH_HTTP_BIND` together with the other `/auth/` routes. The approval link
is built from the origin of `NEST_GOOGLE_REDIRECT_URL`.

On the CLI side:

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_AUTH_URL` | Unset: `https://nest.cerulean.works` (sessions stored for the retired `https://auth.nest.cerulean.works` are kept but not used for it: sign in again) | Origin of your Nest, such as `https://nest.example.com`: the origin of `NEST_GOOGLE_REDIRECT_URL`. `https://` only (`http://` for localhost). `--url` overrides it. |
| `NEST_CLI_CREDENTIALS_FILE` | `$XDG_CONFIG_HOME/nest/credentials.json` (`~/.config/nest/credentials.json`) | Absolute path of the stored sessions. |
