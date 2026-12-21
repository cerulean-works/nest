#!/usr/bin/env python3
"""The prebuilt images a compose.dokploy.yaml deployment runs (#467).

A deployment host never builds: CI (.github/workflows/deploy-images.yml) builds
each image below on GitHub-hosted runners, publishes it to GHCR tagged
`<channel>-<commit>`, and records its digest; a release tag re-tags the release
channel's digests as `v<version>`. The deployment pins each by digest.

Subcommands:

  check [FILE ...]   Fails if a deploy Compose file (default: DEPLOY_COMPOSE_FILES)
                     has a `build:` key, a build pull policy or an `extends:`, or runs
                     a published image from anything but its NEST_*_IMAGE variable.
                     compose.build.yaml must build exactly the published services.
  matrix             The GitHub Actions build matrix, as JSON.
  env CHANNEL DIR    The deployment's NEST_*_IMAGE lines from DIR/<image>.digest files
                     (sha256:<hex> each), for the run summary and artifact.
  resolve CHANNEL REF [--verify]
                     For an operator, off the deployment host: resolves each image's
                     tag (`<channel>-<commit>`, or a release `v<version>`) to its
                     digest and prints the NEST_*_IMAGE lines to paste into the
                     deployment's environment. --verify also checks each digest's
                     build provenance with `gh attestation verify` (main branch,
                     this workflow). Needs `docker buildx` (or skopeo) and registry
                     read access; prints no credential.

See docs/source/deploy-images.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "ghcr.io/cerulean-works"
REPOSITORY = "cerulean-works/nest"
WORKFLOW = ".github/workflows/deploy-images.yml"
PLATFORM = "linux/amd64"
CHANNELS = ("main", "release")
DEPLOY_COMPOSE_FILES = ("compose.dokploy.yaml",)
BUILD_OVERRIDE = "compose.build.yaml"

# name: (variable, build context, Compose services, base-image variable or None).
# The Controller is built once per channel
# (its NEST_BUILD_CHANNEL is baked in); every other image is channel-independent
# and is published under both channels' tags with one digest.
IMAGES = {
    "nest-controller": ("NEST_CONTROLLER_IMAGE", ".", ("controller", "migrate"), None),
    "nest-postgres-tls": (
        "NEST_POSTGRES_TLS_IMAGE",
        "deploy/postgres-tls",
        ("postgres-tls",),
        "NEST_POSTGRES_IMAGE",
    ),
    "nest-grpc-gateway": (
        "NEST_GRPC_GATEWAY_IMAGE",
        "deploy/public-grpc",
        ("grpc-gateway", "grpc-certificate-publisher"),
        "NEST_ENVOY_IMAGE",
    ),
    "nest-grpc-certificates": (
        "NEST_GRPC_CERTIFICATES_IMAGE",
        "deploy/public-grpc",
        ("grpc-certificates",),
        "NEST_LEGO_IMAGE",
    ),
}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
VERSION_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?")


def load_yaml(path: Path) -> dict:
    import yaml  # PyYAML, locked in uv.lock

    with path.open() as stream:
        return yaml.safe_load(stream) or {}


def base_default(variable: str) -> str:
    """The default base image compose.build.yaml builds on, such as
    `envoyproxy/envoy:v1.36.2` for NEST_ENVOY_IMAGE: CI builds on the same one."""
    text = (ROOT / BUILD_OVERRIDE).read_text()
    found = set(re.findall(r"\$\{" + re.escape(variable) + r":-([^}]+)\}", text))
    if len(found) != 1:
        raise SystemExit(f"{BUILD_OVERRIDE}: expected one default for {variable}, got {found}")
    return found.pop()


def check(files: list[Path]) -> list[str]:
    problems = []
    service_image = {
        service: variable for variable, _, services, _ in IMAGES.values() for service in services
    }
    for path in files:
        services = (load_yaml(path).get("services")) or {}
        for name, service in services.items():
            service = service or {}
            where = f"{path.name}: service {name}"
            if "build" in service:
                problems.append(f"{where} has a build: key; deploy files only pull (#467)")
            if service.get("pull_policy") == "build":
                problems.append(f"{where} has pull_policy: build")
            if "extends" in service:
                problems.append(f"{where} uses extends:, which could bring a build: key")
            image = str(service.get("image", ""))
            if not image:
                problems.append(f"{where} has no image:")
            variable = service_image.get(name)
            if variable and not image.startswith("${" + variable + ":-"):
                problems.append(f"{where}: image must be ${{{variable}:-...}}, got {image!r}")
    built = set(load_yaml(ROOT / BUILD_OVERRIDE).get("services") or {})
    if built != set(service_image):
        problems.append(
            f"{BUILD_OVERRIDE} builds {sorted(built)}, but the published services are "
            f"{sorted(service_image)}"
        )
    return problems


def matrix() -> dict:
    include = []
    for name, (variable, context, _, base) in IMAGES.items():
        if name == "nest-controller":
            for channel in CHANNELS:
                include.append(
                    {
                        "image": name,
                        "variable": variable,
                        "context": context,
                        "channels": channel,
                        "build_args": f"NEST_BUILD_CHANNEL={channel}",
                        "base": "",
                        "key": f"{name}-{channel}",
                    }
                )
        else:
            assert base is not None, name
            include.append(
                {
                    "image": name,
                    "variable": variable,
                    "context": context,
                    "channels": " ".join(CHANNELS),
                    "build_args": "",
                    "base": base_default(base),
                    "key": name,
                }
            )
    return {"include": include}


def env_lines(channel: str, digests: dict[str, str]) -> list[str]:
    lines = []
    for name, (variable, *_rest) in IMAGES.items():
        digest = digests.get(name)
        if not digest or not DIGEST.fullmatch(digest):
            raise SystemExit(f"no valid digest for {name} ({channel}): {digest!r}")
        lines.append(f"{variable}={REGISTRY}/{name}@{digest}")
    return lines


def recorded(channel: str, directory: Path) -> dict[str, str]:
    """DIR holds `<key>.digest` files, a key being an image, or for the Controller
    `nest-controller-<channel>`."""
    digests = {}
    for name in IMAGES:
        key = f"{name}-{channel}" if name == "nest-controller" else name
        path = directory / f"{key}.digest"
        if path.is_file():
            digests[name] = path.read_text().strip()
    return digests


def tag_for(channel: str, ref: str) -> str:
    if COMMIT.fullmatch(ref):
        return f"{channel}-{ref}"
    if channel == "release" and VERSION_TAG.fullmatch(ref):
        return ref
    raise SystemExit(
        f"REF must be a full 40-character commit SHA, or for release a vX.Y.Z tag; got {ref!r}"
    )


def remote_digest(reference: str, run=subprocess.run) -> str:
    """The digest a tag resolves to, read from the registry, never from a local
    image: the manifest's own sha256, as `docker pull ...@digest` checks it."""
    if shutil.which("skopeo"):
        raw = run(
            ["skopeo", "inspect", "--raw", f"docker://{reference}"],
            capture_output=True,
            check=True,
        ).stdout
        return "sha256:" + hashlib.sha256(raw).hexdigest()
    out = run(
        ["docker", "buildx", "imagetools", "inspect", reference, "--format", "{{json .Manifest}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)["digest"]


def resolve(channel: str, ref: str, verify: bool, run=subprocess.run) -> list[str]:
    tag = tag_for(channel, ref)
    digests = {}
    for name in IMAGES:
        digest = remote_digest(f"{REGISTRY}/{name}:{tag}", run)
        if not DIGEST.fullmatch(digest):
            raise SystemExit(f"{REGISTRY}/{name}:{tag} resolved to {digest!r}")
        if verify:
            run(
                [
                    "gh",
                    "attestation",
                    "verify",
                    f"oci://{REGISTRY}/{name}@{digest}",
                    "--repo",
                    REPOSITORY,
                    "--signer-workflow",
                    f"{REPOSITORY}/{WORKFLOW}",
                    "--source-ref",
                    "refs/heads/main",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        digests[name] = digest
    return env_lines(channel, digests)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check")
    p.add_argument("files", nargs="*", type=Path)
    sub.add_parser("matrix")
    p = sub.add_parser("env")
    p.add_argument("channel", choices=CHANNELS)
    p.add_argument("directory", type=Path)
    p = sub.add_parser("resolve")
    p.add_argument("channel", choices=CHANNELS)
    p.add_argument("ref")
    p.add_argument("--verify", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "check":
        files = args.files or [ROOT / f for f in DEPLOY_COMPOSE_FILES]
        problems = check(files)
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        if not problems:
            print("OK: " + ", ".join(f.name for f in files) + " pull prebuilt images only")
        return 1 if problems else 0
    if args.command == "matrix":
        print(json.dumps(matrix()))
        return 0
    if args.command == "env":
        print("\n".join(env_lines(args.channel, recorded(args.channel, args.directory))))
        return 0
    print("\n".join(resolve(args.channel, args.ref, args.verify)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
