Point this terminal at the Main deployment, then sign in. Do not set
`NEST_PROFILE`: the hosted profile is Release's.

macOS, Linux and WSL (bash):

```bash
unset NEST_PROFILE NEST_CONTROLLER_TLS_CA_FILE NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
export NEST_AUTH_URL=https://main.nest.cerulean.works
export NEST_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443
export NEST_CONTROLLER_TLS=true
uv run nest login
```

Windows (PowerShell):

```powershell
Remove-Item env:NEST_PROFILE, env:NEST_CONTROLLER_TLS_CA_FILE, env:NEST_HOSTED_SESSION_ADDRESS, env:NEST_PROJECT_ID -ErrorAction SilentlyContinue
$env:NEST_AUTH_URL = "https://main.nest.cerulean.works"
$env:NEST_CONTROLLER_ADDRESS = "grpc.main.nest.cerulean.works:443"
$env:NEST_CONTROLLER_TLS = "true"
uv run nest login
```

```text
To sign in to Nest, open this link in a browser:

    https://main.nest.cerulean.works/auth/cli/approve?code=BCDF-GHJK

and check that it shows the code BCDF-GHJK.
Nest will never ask for your NCHC password or one-time code there.
Waiting for approval...
Signed in to Nest.
```

These settings send your calls to Main's public gateway
`grpc.main.nest.cerulean.works:443` over verified TLS, with the session from
`https://main.nest.cerulean.works`. Main has its own database, so a Release session
or Project does not carry over. Set them in every new terminal you run Nest from
against Main; see [Main development deployment](main-deployment).

**One account per machine file.** The CLI keeps one session per sign-in origin in a
single credentials file (`NEST_CLI_CREDENTIALS_FILE`, by default
`~/.config/nest/credentials.json`, or under `XDG_CONFIG_HOME` when that is set). A
second `nest login` to Main, from any terminal, replaces the account that was signed
in there, and every other terminal using the same file then runs as the new account.
Run `uv run nest auth status` to see who you are before you act.

To use a second account at the same time, give that terminal its own credentials
file (an absolute path) before you sign in:

macOS, Linux and WSL (bash):

```bash
export NEST_CLI_CREDENTIALS_FILE="$HOME/.config/nest/second-account.json"
uv run nest login
```

Windows (PowerShell):

```powershell
$env:NEST_CLI_CREDENTIALS_FILE = "$HOME\.config\nest\second-account.json"
uv run nest login
```

See [Sign in from the command line](cli-login#one-account-per-sign-in-origin).
