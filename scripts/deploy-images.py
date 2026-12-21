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
                     deployment's environment. Each image's revision label must be
                     the commit (a vX tag's commit, from GitHub) and the Controller's
                     channel label the channel. --verify also checks each digest's
                     provenance with `gh attestation verify`: this workflow, on
                     main, from that commit, on a GitHub-hosted runner. Needs
                     skopeo and registry read access; prints no credential.
                     --expect FILE also requires the digests to equal a recorded
                     nest-images-<channel>.env (the approval record).
  check-rendered [--require-digests]
                     Checks `docker compose config --format json` (stdin): no service
                     builds; with --require-digests every image is a digest reference.
  version-tag NAME   Exits 0 only for a release tag name, vX.Y.Z[aN|bN|rcN].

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
# The deploy file's default for an unset or empty NEST_*_IMAGE: a registry under
# `.invalid` (RFC 6761), which never resolves, with a digest no image has. No local
# image can carry that reference, so such a deploy fails at its pull (#467 review).
UNSET_REGISTRY = "nest-image-not-set.invalid"
UNSET_DIGEST = "sha256:" + "0" * 64
# Labels CI sets on every image, checked by `resolve` against the commit and channel
# asked for, so a tag repointed at another commit's or channel's digest is refused.
REVISION_LABEL = "org.opencontainers.image.revision"
CHANNEL_LABEL = "works.cerulean.nest.channel"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
DIGEST_REFERENCE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
# The upstream images the deploy file runs unchanged: their defaults are pinned by
# digest in the file, and a value set for them must be one.
UPSTREAM_IMAGES = {
    "postgres": "NEST_POSTGRES_IMAGE",
    "tailscale": "NEST_TAILSCALE_IMAGE",
}
# The guard's own image is a literal digest reference: no variable, so nothing it
# checks can choose what runs the check (review of #469).
LITERAL_DIGEST_REFERENCE = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")
GUARD = "image-guard"
# Top-level keys a deploy file may use; `include` (or anything else) could load
# services that build, so it is refused (review of #469).
TOP_LEVEL = {"name", "services", "networks", "volumes", "secrets", "configs"}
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
    service_repository = {
        service: repository
        for repository, (_, _, services, _) in IMAGES.items()
        for service in services
    }
    for path in files:
        document = load_yaml(path)
        for key in document:
            if key not in TOP_LEVEL and not str(key).startswith("x-"):
                problems.append(f"{path.name}: top-level {key}: is not allowed in a deploy file")
        services = document.get("services") or {}
        if GUARD not in services:
            problems.append(f"{path.name}: no {GUARD} service")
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
            if name != GUARD:
                needs = (service.get("depends_on") or {}).get(GUARD) or {}
                if needs.get("condition") != "service_completed_successfully":
                    problems.append(
                        f"{where} must depend on {GUARD} (service_completed_successfully)"
                    )
            if name == GUARD and not LITERAL_DIGEST_REFERENCE.fullmatch(image):
                problems.append(
                    f"{where}: image must be a literal <image>@sha256:<digest>, with no "
                    f"variable; got {image!r}"
                )
            upstream = UPSTREAM_IMAGES.get(name)
            if upstream:
                match = re.fullmatch(r"\$\{" + upstream + r":-([^}]+)\}", image)
                if not match or not DIGEST_REFERENCE.fullmatch(match.group(1)):
                    problems.append(
                        f"{where}: image must be ${{{upstream}:-<image>@sha256:<digest>}}, "
                        f"got {image!r}"
                    )
            variable = service_image.get(name)
            if variable and image != unset_default(service_repository[name]):
                problems.append(
                    f"{where}: image must be {unset_default(service_repository[name])}, so an "
                    f"unset {variable} fails closed; got {image!r}"
                )
    if GUARD in services:
        script = " ".join(services[GUARD].get("entrypoint") or [])
        environment = services[GUARD].get("environment") or {}
        for variable in sorted({v for v, *_ in IMAGES.values()} | set(UPSTREAM_IMAGES.values())):
            if f"check {variable} " not in script or variable not in environment:
                problems.append(f"{path.name}: {GUARD} does not check {variable}")
    override = load_yaml(ROOT / BUILD_OVERRIDE).get("services") or {}
    if set(override.get(GUARD) or {}) - {"environment"}:
        problems.append(f"{BUILD_OVERRIDE}: {GUARD} may only set its environment")
    built = {name: service for name, service in override.items() if name != GUARD}
    if set(built) != set(service_image):
        problems.append(
            f"{BUILD_OVERRIDE} builds {sorted(built)}, but the published services are "
            f"{sorted(service_image)}"
        )
    for name, service in built.items():
        if name in service_image:
            local = f"${{{service_image[name]}:-{service_repository[name]}:local}}"
            if (service or {}).get("image") != local:
                problems.append(f"{BUILD_OVERRIDE}: service {name} must build image {local}")
    return problems


def check_rendered(rendered: dict, require_digests: bool) -> list[str]:
    """The effective configuration (`docker compose config --format json`, every
    profile) builds nothing; with `require_digests` every image is a digest
    reference, as a deployment's environment must make it."""
    problems = []
    for name, service in (rendered.get("services") or {}).items():
        if "build" in service or service.get("pull_policy") == "build":
            problems.append(f"rendered service {name} builds")
        image = str(service.get("image", ""))
        if require_digests and not DIGEST_REFERENCE.fullmatch(image):
            problems.append(f"rendered service {name}: image {image!r} is not a digest reference")
        if image.split("/", 1)[0] == UNSET_REGISTRY and require_digests:
            problems.append(f"rendered service {name}: its image variable is unset")
    return problems


def unset_default(repository: str) -> str:
    """The `image:` a deploy file gives a published service, such as
    `${NEST_CONTROLLER_IMAGE:-nest-image-not-set.invalid/nest-controller@sha256:0...}`."""
    variable = IMAGES[repository][0]
    return f"${{{variable}:-{UNSET_REGISTRY}/{repository}@{UNSET_DIGEST}}}"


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


def skopeo(argv: list[str], run, *, text: bool = False):
    if not shutil.which("skopeo"):
        raise SystemExit("resolve needs skopeo (it reads digests and labels from the registry)")
    return run(["skopeo", *argv], capture_output=True, check=True, text=text).stdout


def remote_digest(reference: str, run=subprocess.run) -> str:
    """The digest a tag resolves to, read from the registry, never from a local
    image: the manifest's own sha256, as `docker pull ...@digest` checks it."""
    raw = skopeo(["inspect", "--raw", f"docker://{reference}"], run)
    if isinstance(raw, str):
        raw = raw.encode()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def labels(reference: str, run=subprocess.run) -> dict[str, str]:
    """The linux/amd64 image configuration's labels of a digest reference."""
    out = skopeo(
        ["inspect", "--override-os", "linux", "--override-arch", "amd64", f"docker://{reference}"],
        run,
        text=True,
    )
    return json.loads(out).get("Labels") or {}


def tag_commit(tag: str, run=subprocess.run) -> str:
    """The commit a release tag names, from GitHub (annotated tags peeled)."""
    out = run(
        ["gh", "api", f"repos/{REPOSITORY}/commits/{tag}", "--jq", ".sha"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not COMMIT.fullmatch(out):
        raise SystemExit(f"could not read the commit of {tag}: {out!r}")
    return out


def resolve(channel: str, ref: str, verify: bool, run=subprocess.run) -> list[str]:
    """Each image's digest for CHANNEL at REF, bound to that commit and channel: the
    image's revision label must be the commit and the Controller's channel label the
    channel, and with `verify` its provenance must come from this workflow on main,
    on a GitHub-hosted runner, from that same commit. A tag pointed at any other
    digest (another commit's, or the other channel's Controller) is refused."""
    tag = tag_for(channel, ref)
    commit = ref if COMMIT.fullmatch(ref) else tag_commit(ref, run)
    digests = {}
    for name in IMAGES:
        digest = remote_digest(f"{REGISTRY}/{name}:{tag}", run)
        if not DIGEST.fullmatch(digest):
            raise SystemExit(f"{REGISTRY}/{name}:{tag} resolved to {digest!r}")
        pinned = f"{REGISTRY}/{name}@{digest}"
        found = labels(pinned, run)
        if found.get(REVISION_LABEL) != commit:
            raise SystemExit(
                f"{REGISTRY}/{name}:{tag} is {digest}, built from "
                f"{found.get(REVISION_LABEL)!r}, not {commit}: refused"
            )
        if name == "nest-controller" and found.get(CHANNEL_LABEL) != channel:
            raise SystemExit(
                f"{REGISTRY}/{name}:{tag} is {digest}, the {found.get(CHANNEL_LABEL)!r} "
                f"channel's Controller, not {channel}: refused"
            )
        if verify:
            run(
                [
                    "gh",
                    "attestation",
                    "verify",
                    f"oci://{pinned}",
                    "--repo",
                    REPOSITORY,
                    "--signer-workflow",
                    f"{REPOSITORY}/{WORKFLOW}",
                    "--source-ref",
                    "refs/heads/main",
                    "--source-digest",
                    commit,
                    "--deny-self-hosted-runners",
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
    p.add_argument(
        "--expect",
        type=Path,
        help="a recorded nest-images-<channel>.env; fail unless every line matches it",
    )
    p = sub.add_parser(
        "check-rendered", help="check `docker compose config --format json` on stdin"
    )
    p.add_argument("--require-digests", action="store_true")
    p = sub.add_parser("version-tag", help="exit 0 only for a release tag name, vX.Y.Z[aN|bN|rcN]")
    p.add_argument("name")
    args = parser.parse_args(argv)

    if args.command == "check":
        files = args.files or [ROOT / f for f in DEPLOY_COMPOSE_FILES]
        problems = check(files)
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        if not problems:
            print("OK: " + ", ".join(f.name for f in files) + " pull prebuilt images only")
        return 1 if problems else 0
    if args.command == "check-rendered":
        problems = check_rendered(json.load(sys.stdin), args.require_digests)
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        if not problems:
            print("OK: the rendered configuration builds nothing")
        return 1 if problems else 0
    if args.command == "version-tag":
        if VERSION_TAG.fullmatch(args.name):
            return 0
        print(f"error: {args.name!r} is not a release tag (vX.Y.Z[aN|bN|rcN])", file=sys.stderr)
        return 1
    if args.command == "matrix":
        print(json.dumps(matrix()))
        return 0
    if args.command == "env":
        print("\n".join(env_lines(args.channel, recorded(args.channel, args.directory))))
        return 0
    lines = resolve(args.channel, args.ref, args.verify)
    if args.expect is not None:
        expected = [x.strip() for x in args.expect.read_text().splitlines() if x.strip()]
        if sorted(expected) != sorted(lines):
            print(
                f"error: the registry's digests differ from the record {args.expect}: refused",
                file=sys.stderr,
            )
            for line in sorted(set(lines) ^ set(expected)):
                print(f"  {'record ' if line in expected else 'registry'} {line}", file=sys.stderr)
            return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
