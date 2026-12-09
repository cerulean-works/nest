Point this terminal at the Main deployment, then sign in. Do not set
`NEST_PROFILE`: the hosted profile is Release's. Without these settings, this
build would use that hosted profile, its default.

```bash
unset NEST_PROFILE NEST_CONTROLLER_TLS_CA_FILE NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
export NEST_AUTH_URL=https://main.nest.cerulean.works
export NEST_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443
export NEST_CONTROLLER_TLS=true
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
