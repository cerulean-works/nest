"""Check the rendered deployment's isolation and Dokploy path resolution.

Needs Compose, but no Docker daemon, credentials, or Tailnet connection.
Set NEST_COMPOSE_COMMAND to a standalone Compose binary if needed.
"""

import json
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTROLLER_SETTINGS = {
    "NEST_CONFIG_TOML",
    "NEST_CONTROLLER_BIND",
    "NEST_EXECUTOR",
    "NEST_SLURM_HOST",
    "NEST_SLURM_ACCOUNT",
    "NEST_SLURM_WORKDIR",
    "NEST_LOG_LEVEL",
    "NEST_SSH_TIMEOUT",
    "NEST_RESULT_TIMEOUT",
    "NEST_ENVIRONMENT_TIMEOUT",
    "NEST_POLL_INTERVAL",
    "NEST_ACCOUNTING_INTERVAL",
    "NEST_ACCOUNTING_BATCH",
    "NEST_ACCOUNTING_DEADLINE",
    "NEST_OBSERVE_INTERVAL",
    "NEST_SUBMISSION_RECONCILE",
    "NEST_ADMISSION_ABANDON_AFTER",
    "NEST_SLURM_LOGIN_NODES",
    "NEST_SLURM_SSH_MODE",
    "NEST_SLURM_SSH_USER",
    "NEST_SLURM_PARTITION",
    "NEST_SLURM_TIME",
    "NEST_SLURM_CPUS_PER_NODE",
    "NEST_SLURM_MEMORY_PER_GPU",
    "NEST_SLURM_MEMORY_PER_CPU",
    "NEST_SLURM_CPU_PARTITION",
    "NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION",
    "NEST_SLURM_DISTRIBUTED_CPUS",
    "NEST_SLURM_MAX_GPUS",
    "NEST_SLURM_MAX_NODES",
    "NEST_SLURM_INTERCONNECT_PREFLIGHT",
    "NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT",
    "NEST_SLURM_ENV_BUILD_GPUS",
    "NEST_SLURM_ENV_BUILD_CPUS",
    "NEST_SLURM_ENV_BUILD_PARTITION",
    "NEST_SLURM_ENV_LINK_MODE",
    "NEST_SLURM_ENV_BUILD_APPTAINER",
    "NEST_SLURM_CONTAINER_EXECUTABLE",
    "NEST_SLURM_ENV_BUILD_EXCLUDE",
    "NEST_SLURM_ENV_BUILD_CONSTRAINT",
    "NEST_SLURM_WORKER_EXCLUDE",
    "NEST_SSH_MODES_ALLOWED",
    "NEST_SSH_KNOWN_HOSTS",
    "NEST_SSH_KNOWN_HOSTS_DATA",
    "NEST_SSH_IDENTITY_FILE",
    "NEST_SSH_PRIVATE_KEY",
    "NEST_TLS_CERT_FILE",
    "NEST_TLS_KEY_FILE",
    "NEST_PUBLIC_URL",
    "NEST_CONTROLLER_AUTH",
    "NEST_CONTROLLER_ALLOW_PLAINTEXT",
    "NEST_PROVIDER_ALLOWED_PROJECTS",
    "NEST_PROVIDER_APPROVALS",
    "NEST_EXECUTION_REGISTRY",
    "NEST_EXECUTION_AUTHORITIES",
    "NEST_LEGACY_WORKERS",
    "NEST_CONTROLLER_LOCAL_EXECUTION",
    "NEST_GRPC_MAX_WORKERS",
    "NEST_GRPC_MAX_CONCURRENT_RPCS",
    "NEST_GRPC_MAX_MESSAGE_BYTES",
    "NEST_GRPC_MAX_METADATA_BYTES",
    "NEST_GRPC_RATE_LIMIT_PER_PEER",
    "NEST_GRPC_RATE_LIMIT_PER_USER",
    "NEST_GRPC_RATE_BURST_PER_PEER",
    "NEST_GRPC_RATE_BURST_PER_USER",
    "NEST_GRPC_ALLOWED_PEERS",
    "NEST_GRPC_TRUSTED_PROXIES",
    "NEST_ADMISSION_POLICY",
    "NEST_LIMIT_ACTIVE_PER_USER",
    "NEST_LIMIT_ACTIVE_PER_PROJECT",
    "NEST_LIMIT_ACTIVE_PER_PLATFORM",
    "NEST_LIMIT_CPU_PER_REQUEST",
    "NEST_LIMIT_GPU_PER_REQUEST",
    "NEST_LIMIT_NODES_PER_REQUEST",
    "NEST_LIMIT_CPU_PER_PROJECT",
    "NEST_LIMIT_GPU_PER_PROJECT",
    "NEST_LIMIT_WALLTIME",
    "NEST_LIMIT_MEMORY_PER_NODE",
    "NEST_LIMIT_SUBMISSIONS_PER_MINUTE",
    "NEST_LIMIT_ENVIRONMENT_BUILDS",
    "NEST_LIMIT_BATCH_SCRIPTS",
    "NEST_PUBLIC_PILOT",
    "NEST_DATABASE_URL",
    "NEST_DATABASE_REQUIRED",
    "NEST_DATABASE_TLS_REQUIRED",
    "NEST_DATABASE_PASSWORD_FILE",
    "NEST_DATABASE_SSLMODE",
    "NEST_DATABASE_SSLROOTCERT",
    "NEST_DATABASE_SSLCERT",
    "NEST_DATABASE_SSLKEY",
    "NEST_DATABASE_POOL_MIN_SIZE",
    "NEST_DATABASE_POOL_MAX_SIZE",
    "NEST_DATABASE_CONNECT_TIMEOUT",
    "NEST_DATABASE_POOL_TIMEOUT",
    "NEST_EMAIL_ENABLED",
    "NEST_EMAIL_PROVIDER",
    "NEST_EMAIL_FROM",
    "NEST_EMAIL_MAX_ATTEMPTS",
    "NEST_EMAIL_RETRY_DELAY",
    "NEST_EMAIL_RETRY_MAX_DELAY",
    "NEST_EMAIL_POLL_INTERVAL",
    "NEST_EMAIL_TIMEZONE",
    "NEST_SMTP_HOST",
    "NEST_SMTP_PORT",
    "NEST_SMTP_STARTTLS",
    "NEST_SMTP_IMPLICIT_TLS",
    "NEST_SMTP_USERNAME",
    "NEST_SMTP_PASSWORD",
    "NEST_SMTP_PASSWORD_FILE",
    "NEST_SMTP_CA_FILE",
    "NEST_SMTP_TIMEOUT",
    "NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL",
    "NEST_CONSOLE_CONTROLLER_ADDRESS",
    "NEST_CONSOLE_CONTROLLER_TLS",
    "NEST_CONSOLE_HOSTED_PROFILE",
    "NEST_CONSOLE_INSTALL_REF",
    "NEST_SSH_CONFIG",
    "NEST_TLS_CERT",
    "NEST_TLS_KEY",
    "NEST_DATABASE_PASSWORD",
    "NEST_DATABASE_SSLROOTCERT_DATA",
    "NEST_DATABASE_SSLCERT_DATA",
    "NEST_DATABASE_SSLKEY_DATA",
    "NEST_DATABASE_INTERNAL_CA_FILE",
    "NEST_SMTP_CA",
    "NEST_GOOGLE_CLIENT_ID",
    "NEST_GOOGLE_CLIENT_SECRET",
    "NEST_GOOGLE_CLIENT_SECRET_FILE",
    "NEST_GOOGLE_REDIRECT_URL",
    "NEST_AUTH_HTTP_BIND",
    "NEST_AUTH_ACCESS_TOKEN_TTL",
    "NEST_AUTH_REFRESH_TTL",
    "NEST_AUTH_SESSION_MAX_LIFETIME",
    "NEST_AUTH_SESSION_CLEANUP_INTERVAL",
    "NEST_AUTH_LEGACY_ORIGINS",
    "NEST_WORKLOAD_OIDC_AUDIENCE",
    "NEST_WORKLOAD_TOKEN_TTL",
    "NEST_SERVICE_EXECUTION",
    "NEST_SERVICE_SESSION_LIMIT_MAX",
    "NEST_PLATFORMS_ENV",
}
# Variables that only the Dokploy file's sidecar or PostgreSQL may see.
SIDECAR_ONLY = {"NEST_TAILSCALE_AUTHKEY", "NEST_TAILSCALE_SERVE_CONFIG"}
COMMAND = shlex.split(os.environ.get("NEST_COMPOSE_COMMAND", "docker compose"))


# Every profile of compose.dokploy.yaml, for checks that must see every service.
DOKPLOY_PROFILES = ("local-db", "migrate", "public-grpc", "public-grpc-acme")


def checkout_mounts(rendered):
    """What in a rendered Compose project reads a host path at run time (#246).

    A redeploy re-clones the code checkout, which replaces every directory in it. A
    container the redeploy does not recreate keeps a bind mount of the old, deleted
    directory and sees it empty. Outside Swarm, Compose also bind-mounts a config or
    secret that names a `file`. Returns one description per such mount."""
    problems = []
    for name, service in sorted(rendered.get("services", {}).items()):
        for volume in service.get("volumes") or []:
            if volume.get("type") == "bind":
                problems.append(
                    f"service {name} bind-mounts {volume.get('source')} at {volume.get('target')}"
                )
    for kind in ("configs", "secrets"):
        for name, definition in sorted((rendered.get(kind) or {}).items()):
            if definition.get("file"):
                problems.append(f"{kind[:-1]} {name} is read from the file {definition['file']}")
    return problems


def render(filename, directory=ROOT, *, overrides=(), profiles=(), **settings):
    env = os.environ.copy()
    env.update(
        COMPOSE_PROJECT_NAME="nest-shared-check",
        NEST_SSH_DIR="./ssh",
        NEST_TAILSCALE_AUTHKEY_FILE="./secrets/tailscale-authkey",
        NEST_TAILSCALE_SERVE_DIR="./docker/tailscale-serve",
        NEST_CONTROLLER_HOST_IP="127.0.0.1",
        NEST_CONTROLLER_PORT="50051",
        # compose.dokploy.yaml does not load without it when public-grpc is on (#494).
        NEST_GRPC_ORIGIN_IP_RANGE="172.31.250.8/29",
    )
    env.update(settings)
    result = subprocess.run(
        COMMAND
        + [
            "--env-file",
            "/dev/null",
            "--project-directory",
            str(directory),
            *(arg for name in (filename, *overrides) for arg in ("-f", str(ROOT / name))),
            *(arg for profile in profiles for arg in ("--profile", profile)),
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def main():
    shared = render("compose.tailscale-shared.yaml")
    outbound = render("compose.tailscale.yaml")
    controller, sidecar = (shared["services"][key] for key in ("controller", "tailscale"))
    for service in (controller, sidecar):
        assert not service.get("ports"), "Shared deployment must not publish host ports"
        assert not service.get("privileged")
        assert not service.get("cap_add")
        assert not service.get("devices")
        assert not service.get("network_mode"), "Keep independent bridge namespaces"
        assert not service.get("extends"), "Dokploy must receive self-contained services"
        assert service["labels"]["traefik.enable"] == "false"
        assert set(service["networks"]) == {"tailnet"}
    assert controller["environment"]["NEST_CONTROLLER_BIND"] == "0.0.0.0:50051"
    assert controller["networks"]["tailnet"]["aliases"] == ["controller"]
    assert sidecar["networks"]["tailnet"]["aliases"] == ["tailscale"]
    assert sidecar["environment"]["TS_USERSPACE"] == "true"
    assert sidecar["environment"]["TS_AUTH_ONCE"] == "true"
    assert sidecar["environment"]["TS_AUTHKEY"] == "file:/run/secrets/tailscale_authkey"
    assert sidecar["environment"]["TS_SOCKS5_SERVER"] == ":1055"
    assert "--shields-up=false" in sidecar["environment"]["TS_EXTRA_ARGS"].split()
    assert "--ssh=false" in sidecar["environment"]["TS_EXTRA_ARGS"].split()
    assert sidecar["cap_drop"] == ["ALL"]
    assert controller["read_only"]
    assert controller["volumes"][0]["read_only"]
    assert not controller.get("secrets"), "Controller must not receive the Auth Key"
    assert sidecar["volumes"][0] == outbound["services"]["tailscale"]["volumes"][0]
    assert (
        "--shields-up" in outbound["services"]["tailscale"]["environment"]["TS_EXTRA_ARGS"].split()
    )
    assert outbound["services"]["controller"]["ports"], "Keep original deployment behavior"
    # The four Controller definitions are copies; keep their settings in step.
    controllers = {
        name: render(name)["services"]["controller"]
        for name in ("compose.yaml", "compose-nop.yaml", "compose.tailscale.yaml")
    }
    controllers["compose.tailscale-shared.yaml"] = controller
    dokploy = render("compose.dokploy.yaml", NEST_TAILSCALE_AUTHKEY="")
    controllers["compose.dokploy.yaml"] = dokploy["services"]["controller"]
    for name, service in controllers.items():
        assert set(service["environment"]) == CONTROLLER_SETTINGS, (name, service["environment"])
        assert service["environment"]["NEST_CONTROLLER_BIND"] == "0.0.0.0:50051", name
        assert not service.get("secrets"), f"{name}: Controller must not receive the Auth Key"
        assert service["read_only"], name
        if name == "compose.dokploy.yaml":
            continue
        assert service["volumes"][0]["target"] == "/run/nest-ssh", name
        assert service["volumes"][0]["read_only"], name
    assert not controllers["compose-nop.yaml"].get("ports")
    # HPC Platform Profiles reach every Controller definition from one optional env
    # file, unchanged, so native and Docker deployments read the same settings. No
    # `environment` entry may shadow them with an empty value.
    with tempfile.TemporaryDirectory() as temporary:
        platforms_file = Path(temporary) / "platforms.env"
        platforms = {
            "NEST_PLATFORMS": "campus,lab",
            "NEST_DEFAULT_PLATFORM": "lab",
            "NEST_PLATFORM_CAMPUS_LOGIN_NODES": "login1.example.edu",
            "NEST_PLATFORM_CAMPUS_ACCOUNT": "physics",
            "NEST_PLATFORM_LAB_LOGIN_NODES": "lab-login:2222",
            "NEST_PLATFORM_LAB_ACCOUNT": "lab",
        }
        platforms_file.write_text("".join(f"{k}={v}\n" for k, v in platforms.items()))
        for name in (*controllers, "compose.managed-ssh.yaml"):
            overrides = ("compose.managed-ssh.yaml",) if name == "compose.managed-ssh.yaml" else ()
            service = render(
                "compose.yaml" if overrides else name,
                overrides=overrides,
                NEST_PLATFORMS_ENV_FILE=str(platforms_file),
                NEST_TAILSCALE_AUTHKEY="",
            )["services"]["controller"]
            assert set(service["environment"]) == CONTROLLER_SETTINGS | set(platforms), name
            for key, value in platforms.items():
                assert service["environment"][key] == value, (name, key)
        for service in controllers.values():
            assert not any(
                k.startswith("NEST_PLATFORM") and k != "NEST_PLATFORMS_ENV"
                for k in service["environment"]
            )
    # Mode B renders without .env (render uses --env-file /dev/null), without an SSH
    # directory, and without any Tailscale setting reaching the Controller.
    managed = render(
        "compose.yaml", overrides=("compose.managed-ssh.yaml",), NEST_SSH_DIR="/nonexistent"
    )["services"]["controller"]
    assert not managed.get("volumes"), "Mode B must not need a host mount"
    assert set(managed["environment"]) == CONTROLLER_SETTINGS
    assert managed["environment"]["NEST_SLURM_SSH_MODE"] == "B"
    # The default deployment starts no database: the Controller only receives an
    # external NEST_DATABASE_URL, and nothing waits for or links to PostgreSQL.
    default = render("compose.yaml")
    for name, rendered in (("compose.yaml", default), ("shared", shared), ("outbound", outbound)):
        assert set(rendered["services"]) <= {"controller", "tailscale"}, name
        assert "postgres-data" not in rendered.get("volumes", {}), name
        assert not rendered["services"]["controller"].get("depends_on", {}).get("postgres")
    external = render("compose.yaml", NEST_DATABASE_URL="postgresql://nest@db.example/nest")
    assert (
        external["services"]["controller"]["environment"]["NEST_DATABASE_URL"]
        == "postgresql://nest@db.example/nest"
    )
    # The local-db profile adds only PostgreSQL. The Controller is unchanged, so
    # either service can be started, stopped, or replaced without the other.
    local = render("compose.yaml", profiles=("local-db",))
    assert set(local["services"]) == {"controller", "postgres"}
    assert local["services"]["controller"] == default["services"]["controller"]
    postgres = local["services"]["postgres"]
    assert postgres["profiles"] == ["local-db"]
    assert re.fullmatch(r"postgres:\d+\.\d+(-[a-z]+)?", postgres["image"]), postgres["image"]
    assert postgres["restart"] == "unless-stopped"
    assert postgres["security_opt"] == ["no-new-privileges:true"]
    assert postgres["healthcheck"]["test"][:2] == ["CMD", "pg_isready"]
    # Data lives in a named volume, which `docker compose down` keeps.
    [data] = postgres["volumes"]
    assert data["type"] == "volume", "Database data must be in a named volume"
    assert data["source"] == "postgres-data"
    assert data["target"] == "/var/lib/postgresql/data"
    assert local["volumes"]["postgres-data"]["name"] == "nest-shared-check_postgres-data"
    assert not local["volumes"]["postgres-data"].get("external")
    # The password comes from a file, never from Compose or the environment.
    environment = postgres["environment"]
    assert "POSTGRES_PASSWORD" not in environment
    assert "POSTGRES_HOST_AUTH_METHOD" not in environment
    assert environment["POSTGRES_PASSWORD_FILE"] == "/run/secrets/nest_postgres_password"
    assert [secret["source"] for secret in postgres["secrets"]] == ["nest_postgres_password"]
    assert local["secrets"]["nest_postgres_password"]["file"] == str(
        ROOT / "ssh/nest-postgres-password"
    ), "Default password file is inside NEST_SSH_DIR, shared with the Controller"
    moved = render("compose.yaml", profiles=("local-db",), NEST_POSTGRES_PASSWORD_FILE="/run/pw")
    assert moved["secrets"]["nest_postgres_password"]["file"] == "/run/pw"
    # Published on loopback only, for a native Controller, nest-db, or pg_dump. The
    # server has no TLS, so no variable can widen the interface.
    [port] = postgres["ports"]
    assert (port["host_ip"], port["published"], port["target"]) == ("127.0.0.1", "5432", 5432)
    widened = render("compose.yaml", profiles=("local-db",), NEST_POSTGRES_HOST_IP="0.0.0.0")
    assert widened["services"]["postgres"]["ports"][0]["host_ip"] == "127.0.0.1"
    assert "NEST_POSTGRES_HOST_IP" not in (ROOT / "compose.yaml").read_text()
    # A major-version upgrade can move the image's data directory without edits.
    upgraded = render(
        "compose.yaml",
        profiles=("local-db",),
        NEST_POSTGRES_IMAGE="postgres:18.1",
        NEST_POSTGRES_DATA_DIR="/var/lib/postgresql",
    )["services"]["postgres"]
    assert upgraded["image"] == "postgres:18.1"
    assert upgraded["volumes"][0]["target"] == "/var/lib/postgresql"
    for deployment in (shared, outbound):
        secrets = deployment["services"]["tailscale"]["secrets"]
        assert [secret["source"] for secret in secrets] == ["tailscale_authkey"]
    serve = json.loads((ROOT / "docker/tailscale-serve/serve.json").read_text())
    assert serve == {"TCP": {"50051": {"TCPForward": "controller:50051"}}, "AllowFunnel": {}}

    with tempfile.TemporaryDirectory() as temporary:
        checkout = Path(temporary) / "code"
        checkout.mkdir()
        deployed = render(
            "compose.tailscale-shared.yaml",
            directory=checkout,
            NEST_SSH_DIR="../files/nest-ssh",
            NEST_TAILSCALE_AUTHKEY_FILE="../files/tailscale/authkey",
            NEST_TAILSCALE_SERVE_DIR="../files/tailscale/serve",
        )
        files = checkout.parent / "files"
        assert deployed["services"]["controller"]["volumes"][0]["source"] == str(files / "nest-ssh")
        assert deployed["secrets"]["tailscale_authkey"]["file"] == str(files / "tailscale/authkey")
        assert deployed["services"]["tailscale"]["volumes"][1]["source"] == str(
            files / "tailscale/serve"
        )
    check_dokploy(dokploy)
    check_local_db_tls_configs()
    print(
        "PASS: rendered Compose isolation, Controller and Platform settings, default and local-db "
        "databases, state reuse, and Dokploy paths"
    )


def check_local_db_tls_configs():
    """#127: with the TLS settings unset, every config still has content. Compose
    turns an empty `content` into a bind mount of the project directory (and its
    .env) at the target, so a config must never render without it."""
    local_db = render("compose.dokploy.yaml", profiles=("local-db",), NEST_TAILSCALE_AUTHKEY="")
    configs = local_db.get("configs") or {}
    assert {"nest_postgres_tls_cert", "nest_postgres_tls_key"} <= set(configs), configs
    for name, config in configs.items():
        assert config.get("content") or config.get("file") or config.get("environment"), (
            f"config {name} renders with no source"
        )
    postgres = local_db["services"]["postgres"]
    data, internal = postgres["volumes"]
    # #432: the internal CA changes only the container; the existing cluster's volume,
    # mount point and initialization settings stay exactly as before.
    assert (data["type"], data["source"], data["target"]) == (
        "volume",
        "postgres-data",
        "/var/lib/postgresql/data",
    ), "the data volume"
    # The upstream image pinned by digest (#467 review), on the same release.
    assert postgres["image"].startswith("postgres:17.12-bookworm@sha256:")
    assert postgres["environment"] == {
        "POSTGRES_DB": "nest",
        "POSTGRES_USER": "nest",
        "POSTGRES_PASSWORD_FILE": "/run/secrets/nest_database_password",
        "POSTGRES_INITDB_ARGS": "--encoding=UTF8 --locale=C.UTF-8 --auth-host=scram-sha-256",
    }
    assert local_db["volumes"]["postgres-data"]["name"] == local_db["name"] + "_postgres-data"
    assert (internal["source"], internal["read_only"]) == ("postgres-tls", True)
    labels = postgres["labels"]
    assert labels["works.cerulean.nest.postgres-tls-cert"] == "none", "renewal recreates"
    check_local_db_internal_ca(local_db)


def check_local_db_internal_ca(local_db):
    """#432: the internal CA's keys stay in a volume only postgres-tls mounts; the
    server reads its certificate read-only, the clients only the CA certificates."""
    services = local_db["services"]
    issuer = services["postgres-tls"]
    assert issuer["network_mode"] == "none" and issuer["read_only"]
    assert issuer["cap_drop"] == ["ALL"] and issuer["cap_add"] == ["CHOWN"]
    assert issuer["environment"]["NEST_POSTGRES_TLS_OVERRIDE"] == ""
    assert not {k for k in issuer["environment"] if "KEY" in k or k == "NEST_POSTGRES_TLS_CERT"}
    assert services["postgres"]["depends_on"]["postgres-tls"]["condition"] == "service_healthy"
    mounts = {
        name: {(v["source"], v.get("read_only", False)) for v in service.get("volumes", [])}
        for name, service in services.items()
    }
    for name, volumes in mounts.items():
        if name != "postgres-tls":
            assert not {source for source, _ in volumes} & {"postgres-tls-ca"}, name
    assert ("postgres-tls-trust", True) in mounts["controller"]
    override = render(
        "compose.dokploy.yaml",
        profiles=("local-db",),
        NEST_TAILSCALE_AUTHKEY="",
        NEST_POSTGRES_TLS_CERT="-----BEGIN CERTIFICATE-----",
    )["services"]["postgres-tls"]["environment"]
    assert override["NEST_POSTGRES_TLS_OVERRIDE"] == "true", "only whether it is set"


def check_dokploy_config_file(dokploy):
    """#393: nest.toml reaches the Controller and migrate as inline content. Compose
    cannot mount inline content into a read-only service, so it is a variable."""
    assert not dokploy["services"]["controller"].get("configs")
    assert "nest_config" not in (dokploy.get("configs") or {})
    configured = render(
        "compose.dokploy.yaml",
        profiles=("migrate",),
        NEST_TAILSCALE_AUTHKEY="",
        NEST_CONFIG_TOML="[database]\npool_max_size = 4\n",
    )
    for name in ("controller", "migrate"):
        environment = configured["services"][name]["environment"]
        assert "pool_max_size" in environment["NEST_CONFIG_TOML"], name


def check_dokploy(dokploy):
    """The environment-first file needs no host file and keeps state in volumes."""
    services = dokploy["services"]
    # image-guard (#467) is the one-shot every service waits for; it has no profile.
    assert set(services) == {"image-guard", "controller", "tailscale"}, (
        "Optional services need a profile"
    )
    controller, sidecar = services["controller"], services["tailscale"]
    # No host mount: only the local-db internal CA certificates, read-only (#432).
    [trust] = controller["volumes"]
    assert (trust["type"], trust["source"], trust["read_only"]) == (
        "volume",
        "postgres-tls-trust",
        True,
    )
    assert controller["environment"]["NEST_DATABASE_INTERNAL_CA_FILE"] == (
        trust["target"] + "/ca.crt"
    )
    check_dokploy_config_file(dokploy)
    assert not controller.get("ports") and not sidecar.get("ports")
    assert not controller.get("secrets"), "Controller must not receive the Auth Key"
    assert not set(controller["environment"]) & SIDECAR_ONLY
    assert set(sidecar["environment"]) & {"NEST_TAILSCALE_SERVE_CONFIG"}
    assert not {k for k in sidecar["environment"] if k.startswith("NEST_")} - SIDECAR_ONLY
    assert "TS_AUTHKEY" not in sidecar["environment"], "The Auth Key arrives as a file"
    assert [s["source"] for s in sidecar["secrets"]] == ["tailscale_authkey"]
    assert dokploy["secrets"]["tailscale_authkey"]["environment"] == "NEST_TAILSCALE_AUTHKEY"
    assert sidecar["cap_drop"] == ["ALL"]
    assert sidecar["environment"]["TS_AUTH_ONCE"] == "true"
    assert {"--shields-up=false", "--ssh=false"} <= set(
        sidecar["environment"]["TS_EXTRA_ARGS"].split()
    )
    [state] = sidecar["volumes"]
    assert (state["type"], state["source"]) == ("volume", "tailscale-state")
    # #246: the reviewed Serve default is written by the entrypoint, not mounted.
    assert "TS_SERVE_CONFIG" not in sidecar["environment"]
    check_no_checkout_mounts()
    assert controller["read_only"]
    assert {t.split(":")[0] for t in controller["tmpfs"]} == {"/tmp", "/home/nest/.ssh"}
    # Google sign-in works without a port: the listener binds all interfaces only
    # once a client ID is set, so the stray-setting check still passes without it.
    assert controller["environment"]["NEST_AUTH_HTTP_BIND"] == ""
    google = render("compose.dokploy.yaml", NEST_TAILSCALE_AUTHKEY="", NEST_GOOGLE_CLIENT_ID="id")[
        "services"
    ]["controller"]["environment"]
    assert google["NEST_AUTH_HTTP_BIND"] == "0.0.0.0:8080"
    # CI workload identity stays off unless its audience is set, service execution
    # (D10) stays disabled unless the operator enables it, and all four settings
    # reach the Controller unchanged when they are set.
    assert controller["environment"]["NEST_WORKLOAD_OIDC_AUDIENCE"] == ""
    assert controller["environment"]["NEST_WORKLOAD_TOKEN_TTL"] == ""
    check_service_execution()
    # Optional PostgreSQL and migrations: the password reaches PostgreSQL as a file
    # from NEST_DATABASE_PASSWORD; only the database settings reach `migrate`.
    full = render(
        "compose.dokploy.yaml",
        profiles=("local-db", "migrate"),
        NEST_TAILSCALE_AUTHKEY="",
        NEST_DATABASE_PASSWORD="p@ss:/w?rd#1",
        NEST_DATABASE_URL="postgresql://nest@postgres:5432/nest",
    )
    assert set(full["services"]) == {
        "image-guard",
        "controller",
        "tailscale",
        "postgres",
        "postgres-tls",
        "migrate",
    }
    postgres, migrate = full["services"]["postgres"], full["services"]["migrate"]
    assert "POSTGRES_PASSWORD" not in postgres["environment"]
    assert (
        postgres["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/nest_database_password"
    )
    assert full["secrets"]["nest_database_password"]["environment"] == "NEST_DATABASE_PASSWORD"
    assert not postgres.get("ports"), "No host port: the server has no TLS"
    assert postgres["volumes"][0]["source"] == "postgres-data"
    # The configuration file content holds no secret; nest-db reads only [database].
    assert all(
        k.startswith("NEST_DATABASE_") or k == "NEST_CONFIG_TOML" for k in migrate["environment"]
    )
    assert migrate["command"] == ["nest-db", "upgrade"]
    assert not migrate.get("secrets")
    assert full["services"]["controller"]["environment"]["NEST_DATABASE_PASSWORD"] == (
        "p@ss:/w?rd#1"
    )
    depends = full["services"]["controller"]["depends_on"]
    assert depends["migrate"]["condition"] == "service_completed_successfully"
    assert depends["postgres"]["condition"] == "service_healthy"
    assert not depends["migrate"].get("required", True)
    check_public_gateway()


def check_service_execution():
    """Every Controller definition forwards the CI settings, `disabled` by default."""
    workload = {
        "NEST_WORKLOAD_OIDC_AUDIENCE": "https://auth.nest.example.org/workload",
        "NEST_WORKLOAD_TOKEN_TTL": "300",
        "NEST_SERVICE_EXECUTION": "enabled",
        "NEST_SERVICE_SESSION_LIMIT_MAX": "8",
    }
    for name in (
        "compose.yaml",
        "compose-nop.yaml",
        "compose.tailscale.yaml",
        "compose.tailscale-shared.yaml",
        "compose.dokploy.yaml",
    ):
        default = render(name, NEST_TAILSCALE_AUTHKEY="")["services"]["controller"]
        assert default["environment"]["NEST_SERVICE_EXECUTION"] == "disabled", name
        enabled = render(name, NEST_TAILSCALE_AUTHKEY="", **workload)["services"]["controller"]
        for key, value in workload.items():
            assert enabled["environment"][key] == value, (name, key)


def check_no_checkout_mounts():
    """#246: no service of the redeployed file, in any profile, reads the checkout."""
    rendered = render(
        "compose.dokploy.yaml",
        profiles=DOKPLOY_PROFILES,
        NEST_TAILSCALE_AUTHKEY="",
        NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN="",
        NEST_DATABASE_PASSWORD="p",
    )
    assert set(rendered["services"]) == {
        "image-guard",
        "controller",
        "migrate",
        "postgres",
        "postgres-tls",
        "tailscale",
        "grpc-gateway",
        "grpc-certificate-publisher",
        "grpc-certificates",
        "grpc-origin-range",  # scale 0: only there to require a setting (#494)
    }
    assert rendered["services"]["grpc-origin-range"]["scale"] == 0
    problems = checkout_mounts(rendered)
    assert not problems, (
        "compose.dokploy.yaml must not mount files from the code checkout, which a "
        "redeploy replaces under running containers; bake them into an image instead: "
        + "; ".join(problems)
    )


def check_public_gateway():
    """The public-grpc profiles (H08): the gateway publishes nothing, reaches the
    Controller only on an internal network, and only the ACME client gets the
    Cloudflare token."""
    public = render(
        "compose.dokploy.yaml",
        profiles=("public-grpc", "public-grpc-acme"),
        NEST_TAILSCALE_AUTHKEY="",
        NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN="",
        NEST_GRPC_EDGE_PROXY="10.0.1.7/32",
    )
    services = public["services"]
    assert set(services) == {
        "image-guard",
        "controller",
        "tailscale",
        "grpc-gateway",
        "grpc-certificates",
        "grpc-certificate-publisher",
        "grpc-origin-range",
    }
    # #126: only the publisher makes a pair live. It has no network, no secret and
    # only CHOWN (to give the key to the gateway's group); the gateway reads the
    # volume read-only, and the ACME account state stays with the ACME client.
    publisher = services["grpc-certificate-publisher"]
    assert publisher["network_mode"] == "none" and not publisher.get("networks")
    assert not publisher.get("secrets")
    assert publisher["cap_drop"] == ["ALL"] and publisher["cap_add"] == ["CHOWN"]
    # #246: the scripts come from an image, never a bind of the checkout. #467: that
    # image is prebuilt by CI and pinned by digest; the deploy file builds nothing, and
    # the publisher runs the gateway's image (same base, same files).
    assert publisher["read_only"] and publisher["image"] == services["grpc-gateway"]["image"]
    for name in ("grpc-gateway", "grpc-certificate-publisher", "grpc-certificates"):
        service = services[name]
        assert "build" not in service and service.get("pull_policy") != "build", name
    # Unset, they fall back to a reference that can never be pulled (fail closed).
    unset = "nest-image-not-set.invalid/{}@sha256:" + "0" * 64
    assert services["grpc-gateway"]["image"] == unset.format("nest-grpc-gateway")
    assert services["grpc-certificates"]["image"] == unset.format("nest-grpc-certificates")
    # The development override builds them from deploy/public-grpc as before.
    built = render(
        "compose.dokploy.yaml",
        overrides=("compose.build.yaml",),
        profiles=("public-grpc", "public-grpc-acme"),
        NEST_TAILSCALE_AUTHKEY="",
        NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN="",
        NEST_GRPC_EDGE_PROXY="10.0.1.7/32",
    )["services"]
    assert built["grpc-certificate-publisher"]["build"] == built["grpc-gateway"]["build"]
    for name in ("grpc-gateway", "grpc-certificate-publisher", "grpc-certificates"):
        assert built[name]["pull_policy"] == "build", name
        assert built[name]["build"]["context"] == str(ROOT / "deploy/public-grpc"), name
    assert built["grpc-gateway"]["build"]["args"] == {"BASE_IMAGE": "envoyproxy/envoy:v1.36.2"}
    assert built["grpc-certificates"]["build"]["args"] == {"BASE_IMAGE": "goacme/lego:v4.25.2"}
    assert publisher["entrypoint"] == ["/bin/sh", "/opt/nest-grpc/publish-certificate.sh"]
    assert publisher["command"] == ["--watch"]
    assert publisher["environment"]["NEST_GRPC_GATEWAY_GID"] == "101"
    assert publisher["environment"]["NEST_GRPC_CERT_TRUST"] == "chain"
    assert [v["source"] for v in publisher["volumes"]] == ["grpc-certificates"]
    assert "grpc-acme-state" not in [v["source"] for v in publisher["volumes"]]
    gateway, acme, controller = (
        services["grpc-gateway"],
        services["grpc-certificates"],
        services["controller"],
    )
    for name, service in services.items():
        assert not service.get("ports"), f"{name} must publish no host port"
    assert public["networks"]["grpc-origin"]["internal"] is True
    assert set(gateway["networks"]) == {"grpc-origin", "edge"}
    assert gateway["networks"]["grpc-origin"]["ipv4_address"] == "172.31.250.2"
    assert gateway["networks"]["edge"]["aliases"] == ["nest-grpc-gateway"]
    assert public["networks"]["edge"]["external"] is True
    assert public["networks"]["edge"]["name"] == "dokploy-network"
    assert "grpc-origin" in controller["networks"] and "edge" not in controller["networks"]
    assert gateway["read_only"] and gateway["cap_drop"] == ["ALL"]
    assert gateway["user"] == "101:101"
    assert not gateway.get("secrets") and not controller.get("secrets")
    assert [s["source"] for s in acme["secrets"]] == ["cloudflare_dns_api_token"]
    assert public["secrets"]["cloudflare_dns_api_token"]["environment"] == (
        "NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN"
    )
    [certificates] = gateway["volumes"]
    assert certificates["source"] == "grpc-certificates" and certificates["read_only"]
    assert [v["source"] for v in acme["volumes"]] == ["grpc-certificates", "grpc-acme-state"]
    assert gateway["environment"]["NEST_GRPC_EDGE_PROXY"] == "10.0.1.7/32"
    # Unpinned, the gateway follows Dokploy's Traefik by name (2026-12-06 outage), and
    # its health check reports whether Envoy enforces the edge proxy's current peer.
    assert gateway["environment"]["NEST_GRPC_EDGE_PROXY_NAME"] == "dokploy-traefik"
    assert gateway["environment"]["NEST_GRPC_EDGE_PROXY_REFRESH"] == "10"
    assert gateway["healthcheck"]["test"] == [
        "CMD",
        "/bin/sh",
        "/opt/nest-grpc/gateway-entrypoint.sh",
        "--health",
    ]
    # #109: the gateway dials a name that exists only on grpc-origin. The generic
    # `controller` name also resolves on the edge network Dokploy attaches.
    assert gateway["environment"]["NEST_GRPC_UPSTREAM"] == "controller-grpc-origin:50051"
    assert gateway["environment"]["NEST_GRPC_ORIGIN_SUBNET"] == "172.31.250.0/28"
    assert controller["networks"]["grpc-origin"]["aliases"] == ["controller-grpc-origin"]
    for name, attachment in controller["networks"].items():
        if name != "grpc-origin":
            assert "controller-grpc-origin" not in (attachment or {}).get("aliases", []), name
    for name, service in services.items():
        if name != "controller":
            for attachment in (service.get("networks") or {}).values():
                assert "controller-grpc-origin" not in (attachment or {}).get("aliases", []), name
    assert acme["networks"] == {"acme": None} or set(acme["networks"]) == {"acme"}
    assert "edge" not in acme["networks"] and "grpc-origin" not in acme["networks"]
    assert gateway["labels"]["traefik.enable"] == "false"


if __name__ == "__main__":
    main()
