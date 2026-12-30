# Controller configuration file

The Controller can read its deployment settings from one TOML file, `nest.toml`,
instead of dozens of `NEST_*` environment variables. The file holds the deployment's
shape: the listener, HPC Platforms, database connection options, email, sign-in,
the Console and limits. Secrets stay in the environment.

Every key maps to exactly one existing `NEST_*` variable, so the behavior, defaults
and checks of each setting are those described in
[Environment variables and defaults](configuration). The tables
[below](#reference) are generated from the schema in `nest.config_file`, so they
cannot drift from the code.

## Where the file is read from

The Controller (and `nest-db`, for its `[database]` options) reads the file named by
`NEST_CONFIG_FILE`, or `/etc/nest/nest.toml` when that is unset. `NEST_CONFIG_TOML`
gives the same content inline instead, following the
[credential-source rule](configuration#credential-sources) that the direct form drops
`_FILE`.

- **No file at the default path** and no `NEST_CONFIG_TOML` means none: the
  environment alone configures the Controller, exactly as before.
- **A file named by `NEST_CONFIG_FILE`** must exist. A missing, unreadable or invalid
  file stops the Controller with status 2, before it listens.
- **`NEST_CONFIG_TOML`** holds the whole TOML document, with real line breaks. A value
  on one line (a single-quoted `.env` value) may separate lines with `\n`, as
  `NEST_PLATFORMS_ENV` does. Set it or a file, not both (a file at the default path
  counts).
- `NEST_CONFIG_FILE` and `NEST_CONFIG_TOML` are read only from the environment.
- Every Compose file passes `NEST_CONFIG_TOML` to the Controller, and
  `compose.dokploy.yaml` also to the `migrate` service. Compose cannot mount inline
  content into these read-only services, so the content travels as a variable; with
  Dokploy, paste the file into the **Environment** panel as `NEST_CONFIG_TOML`. With
  the host-file Compose deployments, you can instead mount a file at
  `/etc/nest/nest.toml` with an override file.

To move an existing deployment, see
[Move to a configuration file](deploy#move-to-a-configuration-file).

## Precedence

Built-in default < configuration file < environment variable. A non-empty
environment variable overrides the file's key for it; an empty one (such as Compose's
`${NAME:-}`) means unset, so the file's value applies. Values given in the file join
the Controller's process environment where it leaves them unset, so logging, workers
and every other reader see one configuration.

Some variables are always set before the Controller reads the file, so they
override it:

- **The Controller image** sets `NEST_CONTROLLER_BIND=0.0.0.0:50051` and
  `NEST_WORKER_BUNDLE=/opt/nest/worker-bundle`, in every container deployment,
  including a plain `docker run`. `controller.bind` and `controller.worker_bundle` in
  the file therefore apply only where the variable is set to empty (`-e
  NEST_WORKER_BUNDLE=`), or outside the image.
- **The Compose files** also set `NEST_EXECUTOR` (`slurm` unless set),
  `NEST_LOG_LEVEL` (`INFO`), `NEST_EMAIL_TIMEZONE` (`UTC`), `NEST_SERVICE_EXECUTION`
  (`disabled`) and, with Google sign-in, `NEST_AUTH_HTTP_BIND` (`0.0.0.0:8080`).

Change those through the environment, not the file. They stay in the deprecation
warning, and `config show` lists them as `env (overrides file)` when the file sets
them too.

At startup the Controller logs which file it read, then a deprecation warning that
lists, by name, every environment variable it was given that the file could hold
instead, and a warning naming each file key that an environment variable overrides.
Values are never logged.

The deployment `console` section can also be imported into the database from the
Console's *Runtime settings* page. Once stored there, the database owns its four
runtime fields (`controller_address`, `controller_tls`, `hosted_profile` and
`install_ref`), and env and file values for them are ignored with a warning naming
each field, never its value. `languages` stays startup-only. Importing fences
every earlier Controller release: after the import, every earlier release refuses
to start on this database, and going back then means restoring a backup taken
before the import, so take a backup first. The other sections' precedence is
unchanged until they are imported; see
[Runtime settings](database#runtime-settings).

## Secrets stay in the environment

A secret or inline credential in the file is refused at startup, naming the key:

- `database.password`, `email.smtp.password`, `auth.google.client_secret`;
- inline key, certificate and `known_hosts` material: `tls.key`, `tls.cert`,
  `database.sslkey_data`, `database.sslcert_data`, `database.sslrootcert_data`,
  `email.smtp.ca`, `ssh.private_key`, `ssh.known_hosts_data`, `ssh.config`;
- a `database.url` that contains a password.

Give them as environment variables, or through the existing file forms in
[Credential sources](configuration#credential-sources). The file may hold those
paths, such as `database.password_file` or `tls.key_file`, because a path is not a
secret.

## Validation

The whole file is checked before the Controller starts. An unknown section or key,
a secret, or a value of the wrong TOML type (`ssh.timeout = "30"` instead of `30`) is
an error, and every problem is reported at once. The usual setting checks follow;
their messages name the variable and, for a value from the file, its key:

```text
Invalid Nest configuration:
  - nest.toml: controler is not a known section or key
  - nest.toml: database.password is a secret and is refused in the configuration file: set NEST_DATABASE_PASSWORD in the environment, or set database.password_file to a file holding it
```

## Check and show the configuration

`nest-controller` is installed with Nest. Run it where the Controller runs (inside
its container, with `docker compose exec controller nest-controller ...`), so it sees
the same file, environment and paths:

```bash
nest-controller config check            # validate the file and environment; exit 0 or 2
nest-controller config show             # every setting that is set, with its source
nest-controller config show --all       # include unset settings
nest-controller config show --json
nest-controller config show --database  # also read stored runtime settings
nest-controller config check --file ./nest.toml   # a candidate file
nest-controller config check --file ./nest.toml --unset NEST_PLATFORMS_ENV
```

`--unset NAME` treats an environment variable as unset for the check, so a candidate
can be checked while the variables it replaces are still set; see
[Move to a configuration file](deploy#move-to-a-configuration-file). A configuration
file, or its directory, that group or other users can write is reported in a
startup warning, since its keys decide which login nodes, peers and proxies the
Controller trusts.

`config check` runs the same validation as startup without starting anything or
contacting the database, SMTP server, Google or a Platform. It still checks that
files the settings name exist, so check a candidate file in the Controller's
environment. `config show` prints, for each setting, the file key, the variable,
the source (`file`, `env`, or `env (overrides file)`) and the value. Secrets are
always shown as `<redacted>`, and the database URL's password and query as `***`.
The path of a secret's file, or of the TLS or database client certificate's, is shown only if that file exists, otherwise
`<set, but no such file>` or `<set, but not an absolute path>`.

`config show --database` also reads the stored runtime settings from
`NEST_DATABASE_URL`, read-only (see [Runtime settings](database#runtime-settings)).
A field of a section that has a stored version shows the source `database vN` and
the stored value, `default` when the version leaves it out, or `database vN
(invalid)` without a value when that version does not load; the command then names
the field and its problem and exits 2. It warns when the database lists a
requirement this Controller does not support, which would make it refuse to start.
It exits 3 when the database cannot be read.

## Platforms

`[[platforms]]` replaces the flat `NEST_PLATFORMS`, `NEST_DEFAULT_PLATFORM`,
`NEST_PLATFORM_<ID>_*` and `NEST_PLATFORMS_ENV` settings with one table per Platform,
in order. `controller.default_platform` picks the default; otherwise it is the first.
A partition's own job-shape settings go in a `partition_settings` table named after
the partition:

```toml
[[platforms]]
id = "nano4"
name = "Example cluster"
operator = "example-hpc"
login_nodes = ["login1.example.org", "login2.example.org:2222"]
ssh_user = "nest"
account = "<slurm-account>"
partition = "gpu"
partitions = ["gpu-long"]
workdir = "/work/nest"

[platforms.partition_settings.gpu-long]
max_time = "2-00:00:00"
```

The environment forms keep working and override the file's values variable by
variable. Do not combine `[[platforms]]` with `NEST_PLATFORMS_ENV`, or with the
single-cluster `[slurm]` section: the Controller refuses both, as it refuses the same
mix of variables.

Settings stored in the database, such as Provider approvals in `database` mode and
CI access grants, stay in the database. The file is for the deployment's shape, not
policy that administrators change at run time.

A complete example is in `nest.toml.example` at the root of the repository.

The `[files]` and `[files.s3]` sections hold the settings of file transfer. With `backend = "s3"` the Controller checks the file store before it uses it; the checks and their three outcomes are in the [Controller settings](configuration#controller).

## Reference

<!-- BEGIN GENERATED: nest.config_file.reference_markdown -->

### `[controller]`

| Key | Variable | Type |
| --- | --- | --- |
| `bind` | `NEST_CONTROLLER_BIND` | string |
| `executor` | `NEST_EXECUTOR` | string |
| `log_level` | `NEST_LOG_LEVEL` | string |
| `public_url` | `NEST_PUBLIC_URL` | string |
| `auth` | `NEST_CONTROLLER_AUTH` | string |
| `allow_plaintext` | `NEST_CONTROLLER_ALLOW_PLAINTEXT` | boolean |
| `local_execution` | `NEST_CONTROLLER_LOCAL_EXECUTION` | boolean |
| `execution_registry` | `NEST_EXECUTION_REGISTRY` | string |
| `execution_authorities` | `NEST_EXECUTION_AUTHORITIES` | array of strings |
| `legacy_workers` | `NEST_LEGACY_WORKERS` | string |
| `worker_bundle` | `NEST_WORKER_BUNDLE` | string |
| `provider_approvals` | `NEST_PROVIDER_APPROVALS` | string |
| `provider_allowed_projects` | `NEST_PROVIDER_ALLOWED_PROJECTS` | array of strings |
| `public_pilot` | `NEST_PUBLIC_PILOT` | boolean |
| `default_platform` | `NEST_DEFAULT_PLATFORM` | string |
| `result_timeout` | `NEST_RESULT_TIMEOUT` | number |
| `environment_timeout` | `NEST_ENVIRONMENT_TIMEOUT` | number |
| `poll_interval` | `NEST_POLL_INTERVAL` | number |
| `pending_blocked_timeout` | `NEST_PENDING_BLOCKED_TIMEOUT` | number |
| `pending_limit_timeout` | `NEST_PENDING_LIMIT_TIMEOUT` | number |
| `cancel_blocked_jobs` | `NEST_CANCEL_BLOCKED_JOBS` | boolean |
| `package_download_timeout` | `NEST_PACKAGE_DOWNLOAD_TIMEOUT` | number |
| `accounting_interval` | `NEST_ACCOUNTING_INTERVAL` | number |
| `accounting_batch` | `NEST_ACCOUNTING_BATCH` | integer |
| `accounting_deadline` | `NEST_ACCOUNTING_DEADLINE` | number |
| `observe_interval` | `NEST_OBSERVE_INTERVAL` | integer |
| `submission_reconcile` | `NEST_SUBMISSION_RECONCILE` | boolean |
| `admission_abandon_after` | `NEST_ADMISSION_ABANDON_AFTER` | number |

### `[archive]`

| Key | Variable | Type |
| --- | --- | --- |
| `backend` | `NEST_ARCHIVE_BACKEND` | string |
| `local_dir` | `NEST_ARCHIVE_LOCAL_DIR` | string |
| `interval` | `NEST_ARCHIVE_INTERVAL` | number |
| `batch` | `NEST_ARCHIVE_BATCH` | integer |
| `allow_unsafe` | `NEST_ARCHIVE_ALLOW_UNSAFE` | boolean |
| `sweep` | `NEST_ARCHIVE_SWEEP` | boolean |
| `sweep_allow_unsafe` | `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE` | boolean |
| `retention_days` | `NEST_RETENTION_DAYS` | integer |

### `[scratch]`

| Key | Variable | Type |
| --- | --- | --- |
| `input_delete_at_terminal` | `NEST_INPUT_DELETE_AT_TERMINAL` | boolean |
| `env_gc_days` | `NEST_ENV_GC_DAYS` | integer |
| `disk_check` | `NEST_DISK_CHECK` | boolean |
| `disk_high_percent` | `NEST_DISK_HIGH_PERCENT` | integer |
| `disk_critical_percent` | `NEST_DISK_CRITICAL_PERCENT` | integer |
| `interval` | `NEST_SCRATCH_INTERVAL` | number |
| `allow_unsafe` | `NEST_MAINTENANCE_ALLOW_UNSAFE` | boolean |

### `[archive.s3]`

| Key | Variable | Type |
| --- | --- | --- |
| `bucket` | `NEST_ARCHIVE_S3_BUCKET` | string |
| `region` | `NEST_ARCHIVE_S3_REGION` | string |
| `endpoint` | `NEST_ARCHIVE_S3_ENDPOINT` | string |
| `path_style` | `NEST_ARCHIVE_S3_PATH_STYLE` | boolean |
| `prefix` | `NEST_ARCHIVE_S3_PREFIX` | string |
| `access_key_id` | `NEST_ARCHIVE_S3_ACCESS_KEY_ID` | string |
| `secret_access_key_file` | `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE` | string |
| `secret_access_key` | `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY` | Secret: environment only; use `archive.s3.secret_access_key_file` |

### `[files]`

| Key | Variable | Type |
| --- | --- | --- |
| `backend` | `NEST_FILES_BACKEND` | string |
| `link_seconds` | `NEST_FILES_LINK_SECONDS` | integer |
| `project_bytes` | `NEST_FILES_PROJECT_BYTES` | integer |
| `retention_days` | `NEST_FILES_RETENTION_DAYS` | integer |

### `[files.s3]`

| Key | Variable | Type |
| --- | --- | --- |
| `bucket` | `NEST_FILES_S3_BUCKET` | string |
| `region` | `NEST_FILES_S3_REGION` | string |
| `endpoint` | `NEST_FILES_S3_ENDPOINT` | string |
| `path_style` | `NEST_FILES_S3_PATH_STYLE` | boolean |
| `access_key_id` | `NEST_FILES_S3_ACCESS_KEY_ID` | string |
| `secret_access_key_file` | `NEST_FILES_S3_SECRET_ACCESS_KEY_FILE` | string |
| `encryption_at_rest` | `NEST_FILES_S3_ENCRYPTION_AT_REST` | boolean |
| `secret_access_key` | `NEST_FILES_S3_SECRET_ACCESS_KEY` | Secret: environment only; use `files.s3.secret_access_key_file` |

### `[tls]`

| Key | Variable | Type |
| --- | --- | --- |
| `cert_file` | `NEST_TLS_CERT_FILE` | string |
| `key_file` | `NEST_TLS_KEY_FILE` | string |
| `cert` | `NEST_TLS_CERT` | Secret: environment only; use `tls.cert_file` |
| `key` | `NEST_TLS_KEY` | Secret: environment only; use `tls.key_file` |

### `[grpc]`

| Key | Variable | Type |
| --- | --- | --- |
| `max_workers` | `NEST_GRPC_MAX_WORKERS` | integer |
| `max_concurrent_rpcs` | `NEST_GRPC_MAX_CONCURRENT_RPCS` | integer |
| `max_message_bytes` | `NEST_GRPC_MAX_MESSAGE_BYTES` | integer |
| `max_metadata_bytes` | `NEST_GRPC_MAX_METADATA_BYTES` | integer |
| `rate_limit_per_peer` | `NEST_GRPC_RATE_LIMIT_PER_PEER` | integer |
| `rate_limit_per_user` | `NEST_GRPC_RATE_LIMIT_PER_USER` | integer |
| `rate_burst_per_peer` | `NEST_GRPC_RATE_BURST_PER_PEER` | integer |
| `rate_burst_per_user` | `NEST_GRPC_RATE_BURST_PER_USER` | integer |
| `allowed_peers` | `NEST_GRPC_ALLOWED_PEERS` | array of strings |
| `trusted_proxies` | `NEST_GRPC_TRUSTED_PROXIES` | array of strings |

### `[limits]`

| Key | Variable | Type |
| --- | --- | --- |
| `admission_policy` | `NEST_ADMISSION_POLICY` | string |
| `active_per_user` | `NEST_LIMIT_ACTIVE_PER_USER` | integer |
| `active_per_project` | `NEST_LIMIT_ACTIVE_PER_PROJECT` | integer |
| `active_per_platform` | `NEST_LIMIT_ACTIVE_PER_PLATFORM` | integer |
| `cpu_per_request` | `NEST_LIMIT_CPU_PER_REQUEST` | integer |
| `gpu_per_request` | `NEST_LIMIT_GPU_PER_REQUEST` | integer |
| `nodes_per_request` | `NEST_LIMIT_NODES_PER_REQUEST` | integer |
| `cpu_per_project` | `NEST_LIMIT_CPU_PER_PROJECT` | integer |
| `gpu_per_project` | `NEST_LIMIT_GPU_PER_PROJECT` | integer |
| `walltime` | `NEST_LIMIT_WALLTIME` | string |
| `memory_per_node` | `NEST_LIMIT_MEMORY_PER_NODE` | string |
| `submissions_per_minute` | `NEST_LIMIT_SUBMISSIONS_PER_MINUTE` | integer |
| `environment_builds` | `NEST_LIMIT_ENVIRONMENT_BUILDS` | integer |
| `package_downloads` | `NEST_LIMIT_PACKAGE_DOWNLOADS` | integer |
| `batch_scripts` | `NEST_LIMIT_BATCH_SCRIPTS` | string |

### `[ssh]`

| Key | Variable | Type |
| --- | --- | --- |
| `timeout` | `NEST_SSH_TIMEOUT` | number |
| `modes_allowed` | `NEST_SSH_MODES_ALLOWED` | array of strings |
| `identity_file` | `NEST_SSH_IDENTITY_FILE` | string |
| `known_hosts` | `NEST_SSH_KNOWN_HOSTS` | string |
| `private_key` | `NEST_SSH_PRIVATE_KEY` | Secret: environment only; use `ssh.identity_file` |
| `known_hosts_data` | `NEST_SSH_KNOWN_HOSTS_DATA` | Secret: environment only; use `ssh.known_hosts` |
| `config` | `NEST_SSH_CONFIG` | Secret: environment only |

### `[slurm]`

| Key | Variable | Type |
| --- | --- | --- |
| `host` | `NEST_SLURM_HOST` | string |
| `ssh_mode` | `NEST_SLURM_SSH_MODE` | string |
| `login_nodes` | `NEST_SLURM_LOGIN_NODES` | array of strings |
| `ssh_user` | `NEST_SLURM_SSH_USER` | string |
| `account` | `NEST_SLURM_ACCOUNT` | string |
| `partition` | `NEST_SLURM_PARTITION` | string |
| `time` | `NEST_SLURM_TIME` | string |
| `workdir` | `NEST_SLURM_WORKDIR` | string |
| `compute_network` | `NEST_SLURM_COMPUTE_NETWORK` | string |
| `container_executable` | `NEST_SLURM_CONTAINER_EXECUTABLE` | string |
| `gpu` | `NEST_SLURM_GPU` | string |
| `partitions` | `NEST_SLURM_PARTITIONS` | array of strings |
| `gpu_types` | `NEST_SLURM_GPU_TYPES` | string |
| `gpu_types_file` | `NEST_SLURM_GPU_TYPES_FILE` | string |
| `slurm_profiles` | `NEST_SLURM_SLURM_PROFILES` | string |
| `slurm_profiles_file` | `NEST_SLURM_SLURM_PROFILES_FILE` | string |
| `cpus_per_node` | `NEST_SLURM_CPUS_PER_NODE` | integer |
| `memory_per_gpu` | `NEST_SLURM_MEMORY_PER_GPU` | string |
| `memory_per_cpu` | `NEST_SLURM_MEMORY_PER_CPU` | string |
| `cpu_partition` | `NEST_SLURM_CPU_PARTITION` | string |
| `cpu_only_on_gpu_partition` | `NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION` | string |
| `distributed_cpus` | `NEST_SLURM_DISTRIBUTED_CPUS` | integer |
| `max_gpus` | `NEST_SLURM_MAX_GPUS` | integer |
| `max_nodes` | `NEST_SLURM_MAX_NODES` | integer |
| `env_build_gpus` | `NEST_SLURM_ENV_BUILD_GPUS` | integer |
| `env_build_cpus` | `NEST_SLURM_ENV_BUILD_CPUS` | integer |
| `env_build_partition` | `NEST_SLURM_ENV_BUILD_PARTITION` | string |
| `env_link_mode` | `NEST_SLURM_ENV_LINK_MODE` | string |
| `env_build_apptainer` | `NEST_SLURM_ENV_BUILD_APPTAINER` | string |
| `env_build_exclude` | `NEST_SLURM_ENV_BUILD_EXCLUDE` | string |
| `env_build_constraint` | `NEST_SLURM_ENV_BUILD_CONSTRAINT` | string |
| `worker_exclude` | `NEST_SLURM_WORKER_EXCLUDE` | string |
| `interconnect_preflight` | `NEST_SLURM_INTERCONNECT_PREFLIGHT` | string |
| `interconnect_preflight_timeout` | `NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT` | integer |
| `partition_settings.<partition>.<setting>` | `NEST_SLURM_PARTITION_<KEY>_<SETTING>` | table; see below |

### `[database]`

| Key | Variable | Type |
| --- | --- | --- |
| `url` | `NEST_DATABASE_URL` | string |
| `required` | `NEST_DATABASE_REQUIRED` | boolean |
| `tls_required` | `NEST_DATABASE_TLS_REQUIRED` | boolean |
| `password_file` | `NEST_DATABASE_PASSWORD_FILE` | string |
| `sslmode` | `NEST_DATABASE_SSLMODE` | string |
| `sslrootcert` | `NEST_DATABASE_SSLROOTCERT` | string |
| `sslcert` | `NEST_DATABASE_SSLCERT` | string |
| `sslkey` | `NEST_DATABASE_SSLKEY` | string |
| `internal_ca_file` | `NEST_DATABASE_INTERNAL_CA_FILE` | string |
| `pool_min_size` | `NEST_DATABASE_POOL_MIN_SIZE` | integer |
| `pool_max_size` | `NEST_DATABASE_POOL_MAX_SIZE` | integer |
| `connect_timeout` | `NEST_DATABASE_CONNECT_TIMEOUT` | number |
| `pool_timeout` | `NEST_DATABASE_POOL_TIMEOUT` | number |
| `password` | `NEST_DATABASE_PASSWORD` | Secret: environment only; use `database.password_file` |
| `sslrootcert_data` | `NEST_DATABASE_SSLROOTCERT_DATA` | Secret: environment only; use `database.sslrootcert` |
| `sslcert_data` | `NEST_DATABASE_SSLCERT_DATA` | Secret: environment only; use `database.sslcert` |
| `sslkey_data` | `NEST_DATABASE_SSLKEY_DATA` | Secret: environment only; use `database.sslkey` |

### `[email]`

| Key | Variable | Type |
| --- | --- | --- |
| `enabled` | `NEST_EMAIL_ENABLED` | boolean |
| `provider` | `NEST_EMAIL_PROVIDER` | string |
| `from` | `NEST_EMAIL_FROM` | string |
| `max_attempts` | `NEST_EMAIL_MAX_ATTEMPTS` | integer |
| `retry_delay` | `NEST_EMAIL_RETRY_DELAY` | number |
| `retry_max_delay` | `NEST_EMAIL_RETRY_MAX_DELAY` | number |
| `poll_interval` | `NEST_EMAIL_POLL_INTERVAL` | number |
| `timezone` | `NEST_EMAIL_TIMEZONE` | string |

### `[email.smtp]`

| Key | Variable | Type |
| --- | --- | --- |
| `host` | `NEST_SMTP_HOST` | string |
| `port` | `NEST_SMTP_PORT` | integer |
| `starttls` | `NEST_SMTP_STARTTLS` | boolean |
| `implicit_tls` | `NEST_SMTP_IMPLICIT_TLS` | boolean |
| `username` | `NEST_SMTP_USERNAME` | string |
| `password_file` | `NEST_SMTP_PASSWORD_FILE` | string |
| `ca_file` | `NEST_SMTP_CA_FILE` | string |
| `timeout` | `NEST_SMTP_TIMEOUT` | number |
| `password` | `NEST_SMTP_PASSWORD` | Secret: environment only; use `email.smtp.password_file` |
| `ca` | `NEST_SMTP_CA` | Secret: environment only; use `email.smtp.ca_file` |

### `[auth]`

| Key | Variable | Type |
| --- | --- | --- |
| `http_bind` | `NEST_AUTH_HTTP_BIND` | string |
| `access_token_ttl` | `NEST_AUTH_ACCESS_TOKEN_TTL` | number |
| `refresh_ttl` | `NEST_AUTH_REFRESH_TTL` | number |
| `session_max_lifetime` | `NEST_AUTH_SESSION_MAX_LIFETIME` | number |
| `legacy_origins` | `NEST_AUTH_LEGACY_ORIGINS` | array of strings |
| `session_cleanup_interval` | `NEST_AUTH_SESSION_CLEANUP_INTERVAL` | number |

### `[auth.google]`

| Key | Variable | Type |
| --- | --- | --- |
| `client_id` | `NEST_GOOGLE_CLIENT_ID` | string |
| `client_secret_file` | `NEST_GOOGLE_CLIENT_SECRET_FILE` | string |
| `redirect_url` | `NEST_GOOGLE_REDIRECT_URL` | string |
| `client_secret` | `NEST_GOOGLE_CLIENT_SECRET` | Secret: environment only; use `auth.google.client_secret_file` |

### `[console]`

| Key | Variable | Type |
| --- | --- | --- |
| `controller_address` | `NEST_CONSOLE_CONTROLLER_ADDRESS` | string |
| `controller_tls` | `NEST_CONSOLE_CONTROLLER_TLS` | boolean |
| `hosted_profile` | `NEST_CONSOLE_HOSTED_PROFILE` | string |
| `install_ref` | `NEST_CONSOLE_INSTALL_REF` | string |
| `languages` | `NEST_CONSOLE_LANGUAGES` | array of strings |

### `[workload]`

| Key | Variable | Type |
| --- | --- | --- |
| `oidc_audience` | `NEST_WORKLOAD_OIDC_AUDIENCE` | string |
| `token_ttl` | `NEST_WORKLOAD_TOKEN_TTL` | number |
| `service_execution` | `NEST_SERVICE_EXECUTION` | string |
| `service_session_limit_max` | `NEST_SERVICE_SESSION_LIMIT_MAX` | integer |

### `[bootstrap]`

| Key | Variable | Type |
| --- | --- | --- |
| `admin_google_email` | `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL` | string |

### `[[platforms]]`

One table per HPC Platform, in order; the first is the default unless
`controller.default_platform` names another. Together they set `NEST_PLATFORMS`.

| Key | Variable | Type |
| --- | --- | --- |
| `id` | An entry of `NEST_PLATFORMS` | string, required |
| `ssh_mode` | `NEST_PLATFORM_<ID>_SSH_MODE` | string |
| `login_nodes` | `NEST_PLATFORM_<ID>_LOGIN_NODES` | array of strings |
| `ssh_user` | `NEST_PLATFORM_<ID>_SSH_USER` | string |
| `account` | `NEST_PLATFORM_<ID>_ACCOUNT` | string |
| `partition` | `NEST_PLATFORM_<ID>_PARTITION` | string |
| `time` | `NEST_PLATFORM_<ID>_TIME` | string |
| `workdir` | `NEST_PLATFORM_<ID>_WORKDIR` | string |
| `operator` | `NEST_PLATFORM_<ID>_OPERATOR` | string |
| `name` | `NEST_PLATFORM_<ID>_NAME` | string |
| `compute_network` | `NEST_PLATFORM_<ID>_COMPUTE_NETWORK` | string |
| `container_executable` | `NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE` | string |
| `gpu` | `NEST_PLATFORM_<ID>_GPU` | string |
| `partitions` | `NEST_PLATFORM_<ID>_PARTITIONS` | array of strings |
| `gpu_types` | `NEST_PLATFORM_<ID>_GPU_TYPES` | string |
| `gpu_types_file` | `NEST_PLATFORM_<ID>_GPU_TYPES_FILE` | string |
| `slurm_profiles` | `NEST_PLATFORM_<ID>_SLURM_PROFILES` | string |
| `slurm_profiles_file` | `NEST_PLATFORM_<ID>_SLURM_PROFILES_FILE` | string |
| `cpus_per_node` | `NEST_PLATFORM_<ID>_CPUS_PER_NODE` | integer |
| `memory_per_gpu` | `NEST_PLATFORM_<ID>_MEMORY_PER_GPU` | string |
| `memory_per_cpu` | `NEST_PLATFORM_<ID>_MEMORY_PER_CPU` | string |
| `cpu_partition` | `NEST_PLATFORM_<ID>_CPU_PARTITION` | string |
| `cpu_only_on_gpu_partition` | `NEST_PLATFORM_<ID>_CPU_ONLY_ON_GPU_PARTITION` | string |
| `distributed_cpus` | `NEST_PLATFORM_<ID>_DISTRIBUTED_CPUS` | integer |
| `max_gpus` | `NEST_PLATFORM_<ID>_MAX_GPUS` | integer |
| `max_nodes` | `NEST_PLATFORM_<ID>_MAX_NODES` | integer |
| `env_build_gpus` | `NEST_PLATFORM_<ID>_ENV_BUILD_GPUS` | integer |
| `env_build_cpus` | `NEST_PLATFORM_<ID>_ENV_BUILD_CPUS` | integer |
| `env_build_partition` | `NEST_PLATFORM_<ID>_ENV_BUILD_PARTITION` | string |
| `env_link_mode` | `NEST_PLATFORM_<ID>_ENV_LINK_MODE` | string |
| `env_build_apptainer` | `NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER` | string |
| `env_build_exclude` | `NEST_PLATFORM_<ID>_ENV_BUILD_EXCLUDE` | string |
| `env_build_constraint` | `NEST_PLATFORM_<ID>_ENV_BUILD_CONSTRAINT` | string |
| `worker_exclude` | `NEST_PLATFORM_<ID>_WORKER_EXCLUDE` | string |
| `partition_settings.<partition>.<setting>` | `NEST_PLATFORM_<ID>_PARTITION_<KEY>_<SETTING>` | table; see below |

### `partition_settings.<partition>`

A partition's own job-shape settings, in a `[[platforms]]` entry or in `[slurm]`.
`<partition>` is the partition's name as listed in `partitions`; `<KEY>` is that
name in upper case with `-` and `.` written as `_`.

| Key | Variable suffix | Type |
| --- | --- | --- |
| `cpus_per_node` | `PARTITION_<KEY>_CPUS_PER_NODE` | integer |
| `memory_per_gpu` | `PARTITION_<KEY>_MEMORY_PER_GPU` | string |
| `memory_per_cpu` | `PARTITION_<KEY>_MEMORY_PER_CPU` | string |
| `distributed_cpus` | `PARTITION_<KEY>_DISTRIBUTED_CPUS` | integer |
| `max_gpus` | `PARTITION_<KEY>_MAX_GPUS` | integer |
| `max_nodes` | `PARTITION_<KEY>_MAX_NODES` | integer |
| `max_time` | `PARTITION_<KEY>_MAX_TIME` | string |

<!-- END GENERATED: nest.config_file.reference_markdown -->
