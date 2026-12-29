"""Prebuilt, digest-pinned deploy images (#467): scripts/deploy-images.py, the
Deploy images workflow and the deployment doctor's image_pinning check."""

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-images.py"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-images.yml"
BUILD_IMAGE = ROOT / "scripts" / "build-deploy-image.sh"
DOCTOR = ROOT / "scripts" / "nest-deploy-doctor.py"
requires_repository = unittest.skipUnless(
    SCRIPT.is_file() and (ROOT / "compose.dokploy.yaml").is_file(), "needs the repository"
)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


DIGEST = "sha256:" + "ab" * 32
COMMIT = "0123456789abcdef0123456789abcdef01234567"


@requires_repository
class DeployComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = load("deploy_images", SCRIPT)

    def test_the_deploy_files_build_nothing(self):
        self.assertEqual(
            self.images.check([ROOT / f for f in self.images.DEPLOY_COMPOSE_FILES]), []
        )
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "check"], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def check_text(self, text: str) -> list[str]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compose.dokploy.yaml"
            path.write_text(text)
            return self.images.check([path])

    def test_a_build_key_fails(self):
        problems = self.check_text(
            "services:\n  controller:\n    image: ${NEST_CONTROLLER_IMAGE:-x}\n    build: .\n"
        )
        self.assertTrue(any("has a build: key" in p for p in problems), problems)

    def test_a_build_pull_policy_extends_or_fixed_image_fails(self):
        problems = self.check_text(
            "services:\n"
            "  controller:\n    image: ${NEST_CONTROLLER_IMAGE:-x}\n    pull_policy: build\n"
            "  grpc-gateway:\n    image: ghcr.io/cerulean-works/nest-grpc-gateway:main\n"
            "  migrate:\n    extends: {file: other.yaml, service: migrate}\n"
            "    image: ${NEST_CONTROLLER_IMAGE:-x}\n"
        )
        text = "\n".join(problems)
        self.assertIn("pull_policy: build", text)
        self.assertIn("unset NEST_GRPC_GATEWAY_IMAGE fails closed", text)
        self.assertIn("uses extends:", text)

    def test_an_unset_image_must_fail_closed(self):
        """Review of #469 (P2): a local fallback such as `nest-controller:local` (or an
        empty `:-`) would run whatever stale image the host has under that name."""
        for fallback in (
            "nest-controller:local",
            "",
            "ghcr.io/cerulean-works/nest-controller:main",
        ):
            with self.subTest(fallback=fallback):
                problems = self.check_text(
                    f"services:\n  controller:\n    image: ${{NEST_CONTROLLER_IMAGE:-{fallback}}}\n"
                )
                self.assertTrue(any("fails closed" in p for p in problems), problems)
        default = self.images.unset_default("nest-controller")
        self.assertRegex(
            default,
            r"^\$\{NEST_CONTROLLER_IMAGE:-nest-image-not-set\.invalid/nest-controller@sha256:0{64}\}$",
        )
        compose = (ROOT / "compose.dokploy.yaml").read_text()
        for repository in self.images.IMAGES:
            self.assertIn(f"image: {self.images.unset_default(repository)}", compose)
        self.assertNotIn(":local}", compose)

    def test_the_override_builds_exactly_the_published_services(self):
        import yaml

        built = yaml.safe_load((ROOT / "compose.build.yaml").read_text())["services"]
        # The override only switches the image guard to development mode.
        self.assertEqual(
            built.pop("image-guard"), {"environment": {"NEST_IMAGE_GUARD": "development"}}
        )
        published = {
            service: (repository, variable)
            for repository, (variable, _, services, _) in self.images.IMAGES.items()
            for service in services
        }
        self.assertEqual(set(built), set(published))
        for name, service in built.items():
            repository, variable = published[name]
            self.assertEqual(service["pull_policy"], "build", name)
            # A buildable local tag: the deploy file's fail-closed default is not one.
            self.assertEqual(service["image"], f"${{{variable}:-{repository}:local}}", name)

    def test_the_matrix_builds_each_image_on_the_override_base(self):
        include = self.images.matrix()["include"]
        keys = [entry["key"] for entry in include]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIn("nest-controller-main", keys)
        self.assertIn("nest-controller-release", keys)
        self.assertEqual({e["image"] for e in include}, set(self.images.IMAGES))
        bases = {e["image"]: e["base"] for e in include}
        override = (ROOT / "compose.build.yaml").read_text()
        self.assertIn("${NEST_ENVOY_IMAGE:-" + bases["nest-grpc-gateway"] + "}", override)
        self.assertIn("${NEST_LEGO_IMAGE:-" + bases["nest-grpc-certificates"] + "}", override)
        self.assertIn("${NEST_POSTGRES_IMAGE:-" + bases["nest-postgres-tls"] + "}", override)
        # The deployed PostgreSQL and the TLS sidecar's base are one release.
        compose = (ROOT / "compose.dokploy.yaml").read_text()
        self.assertIn("${NEST_POSTGRES_IMAGE:-" + bases["nest-postgres-tls"] + "@sha256:", compose)
        for entry in include:
            channels = entry["channels"].split()
            if entry["image"] == "nest-controller":
                self.assertEqual(entry["build_args"], f"NEST_BUILD_CHANNEL={channels[0]}")
            else:
                self.assertEqual(channels, ["main", "release"])

    def test_env_lines_need_a_digest_for_every_image(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for key in ("nest-controller-release", "nest-postgres-tls", "nest-grpc-gateway"):
                (path / f"{key}.digest").write_text(DIGEST + "\n")
            with self.assertRaises(SystemExit):
                self.images.env_lines("release", self.images.recorded("release", path))
            (path / "nest-grpc-certificates.digest").write_text(DIGEST)
            lines = self.images.env_lines("release", self.images.recorded("release", path))
            with self.assertRaises(SystemExit):  # the main Controller is missing
                self.images.env_lines("main", self.images.recorded("main", path))
        self.assertEqual(
            lines[0], f"NEST_CONTROLLER_IMAGE=ghcr.io/cerulean-works/nest-controller@{DIGEST}"
        )
        self.assertTrue(
            all(re.fullmatch(r"NEST_\w+_IMAGE=ghcr\.io/\S+@sha256:[0-9a-f]{64}", x) for x in lines)
        )

    def fake_registry(self, *, revision=COMMIT, channel="release", verify_ok=True, tag_sha=COMMIT):
        """A `run` answering skopeo (manifest and labels), `gh api` and
        `gh attestation verify`, and recording every call."""
        calls = []
        manifest = b'{"schemaVersion": 2}'

        class Done:
            def __init__(self, stdout):
                self.stdout = stdout

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["skopeo", "inspect", "--raw"]:
                return Done(manifest)
            if argv[:2] == ["skopeo", "inspect"]:
                labels = {"org.opencontainers.image.revision": revision}
                labels["works.cerulean.nest.channel"] = (
                    channel if "nest-controller@" in argv[-1] else "main release"
                )
                return Done(json.dumps({"Labels": labels}))
            if argv[:2] == ["gh", "api"]:
                return Done(tag_sha + "\n")
            if argv[:3] == ["gh", "attestation", "verify"]:
                if not verify_ok:
                    raise subprocess.CalledProcessError(1, argv)
                return Done(b"")
            raise AssertionError(argv)

        return run, calls, "sha256:" + hashlib.sha256(manifest).hexdigest()

    def resolve(self, channel, ref, verify, run):
        real = self.images.shutil.which
        self.images.shutil.which = lambda name: "/usr/bin/" + name
        try:
            return self.images.resolve(channel, ref, verify, run=run)
        finally:
            self.images.shutil.which = real

    def test_resolve_pins_the_registry_digest_bound_to_commit_and_channel(self):
        run, calls, digest = self.fake_registry()
        lines = self.resolve("release", COMMIT, True, run)
        self.assertTrue(all(line.endswith("@" + digest) for line in lines), lines)
        inspected = [c[-1] for c in calls if c[:3] == ["skopeo", "inspect", "--raw"]]
        self.assertIn(
            f"docker://ghcr.io/cerulean-works/nest-controller:release-{COMMIT}", inspected
        )
        verified = [c for c in calls if c[:3] == ["gh", "attestation", "verify"]]
        self.assertEqual(len(verified), len(self.images.IMAGES))
        for argv in verified:
            self.assertIn("cerulean-works/nest/.github/workflows/deploy-images.yml", argv)
            self.assertEqual(argv[argv.index("--source-ref") + 1], "refs/heads/main")
            self.assertEqual(argv[argv.index("--source-digest") + 1], COMMIT)
            self.assertIn("--deny-self-hosted-runners", argv)
            self.assertIn("@" + digest, argv[3])

    def test_a_release_tag_is_bound_to_its_commit(self):
        run, calls, _ = self.fake_registry()
        self.resolve("release", "v0.1.0b2", True, run)
        self.assertIn(
            ["gh", "api", "repos/cerulean-works/nest/commits/v0.1.0b2", "--jq", ".sha"], calls
        )
        verified = [c for c in calls if c[:3] == ["gh", "attestation", "verify"]]
        self.assertEqual(verified[0][verified[0].index("--source-digest") + 1], COMMIT)

    def test_a_repointed_tag_is_refused(self):
        """Review of #469 (P2): another commit's digest, or the other channel's
        Controller of the same commit, under `release-<commit>`, is never accepted."""
        cases = {
            "another commit": {"revision": "f" * 40},
            "the main channel": {"channel": "main"},
            "a tag on another commit": {"tag_sha": "e" * 40},
        }
        for name, kwargs in cases.items():
            with self.subTest(name), self.assertRaises(SystemExit) as raised:
                run, _, _ = self.fake_registry(**kwargs)
                ref = "v0.1.0b2" if "tag_sha" in kwargs else COMMIT
                self.resolve("release", ref, False, run)
            self.assertTrue(str(raised.exception.code).endswith(": refused"), raised.exception.code)
        run, _, _ = self.fake_registry(verify_ok=False)
        with self.assertRaises(subprocess.CalledProcessError):
            self.resolve("release", COMMIT, True, run)

    def test_resolve_needs_skopeo(self):
        real = self.images.shutil.which
        self.images.shutil.which = lambda name: None
        try:
            with self.assertRaises(SystemExit):
                self.images.resolve("main", COMMIT, False, run=lambda *a, **k: None)
        finally:
            self.images.shutil.which = real

    def test_refs_are_full_commits_or_release_tags(self):
        self.assertEqual(self.images.tag_for("main", COMMIT), f"main-{COMMIT}")
        self.assertEqual(self.images.tag_for("release", "v0.1.0b2"), "v0.1.0b2")
        for channel, ref in (("main", "v0.1.0"), ("main", "main"), ("release", COMMIT[:12])):
            with self.subTest(ref=ref), self.assertRaises(SystemExit):
                self.images.tag_for(channel, ref)

    def test_only_release_tag_names_are_promoted(self):
        """Review of #469 (P3): a stray v* ref writes no immutable image tag."""
        for name, code in (
            ("v0.1.0", 0),
            ("v1.2.3rc4", 0),
            ("vtest", 1),
            ("v1.2", 1),
            ("v1.2.3-x", 1),
        ):
            with self.subTest(name):
                self.assertEqual(self.images.main(["version-tag", name]), code)


@requires_repository
class ImageGuardTests(unittest.TestCase):
    """Review of #469 (P2): the deploy file refuses, before any service starts, an
    image that is not pinned by digest. Runs the guard's own script with /bin/sh."""

    PINNED = "ghcr.io/cerulean-works/nest-controller@" + DIGEST

    @classmethod
    def setUpClass(cls):
        import yaml

        compose = yaml.safe_load((ROOT / "compose.dokploy.yaml").read_text())
        cls.services = compose["services"]
        guard = cls.services["image-guard"]
        cls.script = guard["entrypoint"][2].replace("$$", "$")
        cls.defaults = guard["environment"]

    def guard(self, **environment):
        env = {"PATH": "/usr/bin:/bin"}
        for name, expression in self.defaults.items():
            match = re.fullmatch(r"\$\{(\w+):-(.*)\}", expression)
            assert match and match.group(1) == name, expression
            env[name] = environment.get(name) or match.group(2)
        env.update({k: v for k, v in environment.items() if k not in env})
        return subprocess.run(
            ["/bin/sh", "-c", self.script], env=env, capture_output=True, text=True, check=False
        )

    def test_every_service_waits_for_the_guard(self):
        for name, service in self.services.items():
            if name == "image-guard":
                continue
            with self.subTest(name):
                self.assertEqual(
                    service["depends_on"]["image-guard"],
                    {"condition": "service_completed_successfully"},
                )
        guard = self.services["image-guard"]
        self.assertEqual(guard["network_mode"], "none")
        self.assertEqual(guard["cap_drop"], ["ALL"])
        self.assertNotIn("profiles", guard)

    def test_digests_pass_and_anything_else_is_refused(self):
        tls = {"COMPOSE_PROFILES": "local-db,migrate", "NEST_POSTGRES_TLS_IMAGE": self.PINNED}
        cases = {
            "controller unset": ({}, 1),
            "controller pinned": ({"NEST_CONTROLLER_IMAGE": self.PINNED}, 0),
            "controller tag": ({"NEST_CONTROLLER_IMAGE": "nest-controller:main"}, 1),
            "short digest": ({"NEST_CONTROLLER_IMAGE": "x@sha256:abc"}, 1),
            "upper-case digest": ({"NEST_CONTROLLER_IMAGE": "x@" + DIGEST.upper()}, 1),
            "local-db with its image unset": (
                {"NEST_CONTROLLER_IMAGE": self.PINNED, "COMPOSE_PROFILES": "local-db"},
                1,
            ),
            "local-db pinned": ({"NEST_CONTROLLER_IMAGE": self.PINNED, **tls}, 0),
            "postgres by tag": (
                {"NEST_CONTROLLER_IMAGE": self.PINNED, **tls, "NEST_POSTGRES_IMAGE": "postgres:17"},
                1,
            ),
            "gateway by tag with its profile off": (
                {"NEST_CONTROLLER_IMAGE": self.PINNED, "NEST_GRPC_GATEWAY_IMAGE": "gw:1"},
                1,
            ),
            "gateway unset with its profile on": (
                {
                    "NEST_CONTROLLER_IMAGE": self.PINNED,
                    "COMPOSE_PROFILES": "public-grpc",
                    "NEST_GRPC_ORIGIN_IP_RANGE": "172.31.250.8/29",
                },
                1,
            ),
            "every profile on with the gateway unset": (
                {
                    "NEST_CONTROLLER_IMAGE": self.PINNED,
                    "COMPOSE_PROFILES": "*",
                    "NEST_GRPC_ORIGIN_IP_RANGE": "172.31.250.8/29",
                },
                1,
            ),
            "tailscale by tag": (
                {
                    "NEST_CONTROLLER_IMAGE": self.PINNED,
                    "NEST_TAILSCALE_IMAGE": "tailscale/tailscale:latest",
                },
                1,
            ),
            "development override": ({"NEST_IMAGE_GUARD": "development"}, 0),
        }
        for name, (environment, code) in cases.items():
            with self.subTest(name):
                done = self.guard(**environment)
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                if code:
                    self.assertIn("refusing to deploy", done.stderr)

    def test_a_range_that_does_not_reserve_the_gateway_is_refused(self):
        """#494: a range Docker would refuse, or that holds the gateway's address, stops
        the guard-first command. The expected results agree with the doctor's."""
        pinned = {
            "NEST_CONTROLLER_IMAGE": self.PINNED,
            "NEST_GRPC_GATEWAY_IMAGE": self.PINNED,
            "NEST_POSTGRES_TLS_IMAGE": self.PINNED,
            "NEST_GRPC_CERTIFICATES_IMAGE": self.PINNED,
        }
        origin = {
            "NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/28",
            "NEST_GRPC_GATEWAY_ADDRESS": "10.253.250.3",
        }
        cases = {
            "10.253.250.8/29": None,
            "10.253.250.4/30": None,
            "": "is not an IPv4 network",
            "10.253.250.0/28": "contains NEST_GRPC_GATEWAY_ADDRESS",
            "10.253.250.0/30": "contains NEST_GRPC_GATEWAY_ADDRESS",
            "10.253.251.8/29": "is not inside",
            "10.253.0.0/16": "is not inside",
            "0.0.0.0/0": "is not inside",
            "10.253.250.8/31": "must be a /30 or larger",
            "10.253.250.9/29": "is not an IPv4 network",
            "10.253.250.8": "is not an IPv4 network",
            "10.253.250.8/33": "is not an IPv4 network",
            "10.253.250.8/29/1": "is not an IPv4 network",
            "10.253.250.08/29": "is not an IPv4 network",
            "10.253.250.256/29": "is not an IPv4 network",
            "10.253.250/29": "is not an IPv4 network",
            "*/29": "is not an IPv4 network",
            "$(id)/29": "is not an IPv4 network",
            "fd00::/64": "is not an IPv4 network",
        }
        for profiles in ("public-grpc", "local-db,public-grpc", "*"):
            for ip_range, problem in cases.items():
                with self.subTest(profiles=profiles, ip_range=ip_range):
                    done = self.guard(
                        **pinned,
                        **origin,
                        COMPOSE_PROFILES=profiles,
                        NEST_GRPC_ORIGIN_IP_RANGE=ip_range,
                    )
                    self.assertEqual(done.returncode, 1 if problem else 0, done.stderr)
                    if problem:
                        self.assertIn(f"NEST_GRPC_ORIGIN_IP_RANGE {problem}", done.stderr)
        for changes, problem in (
            ({"NEST_GRPC_GATEWAY_ADDRESS": "10.253.251.3"}, "is not a host of"),
            ({"NEST_GRPC_GATEWAY_ADDRESS": "10.253.250.15"}, "is not a host of"),
            ({"NEST_GRPC_GATEWAY_ADDRESS": "gateway"}, "is not an IPv4 address"),
            ({"NEST_GRPC_ORIGIN_SUBNET": "10.253.250.1/28"}, "is not an IPv4 network"),
        ):
            with self.subTest(changes):
                done = self.guard(
                    **pinned,
                    **{**origin, **changes},
                    COMPOSE_PROFILES="public-grpc",
                    NEST_GRPC_ORIGIN_IP_RANGE="10.253.250.8/29",
                )
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn(problem, done.stderr)
        # Without the profile nothing new is required, whatever the setting says.
        for profiles in ("", "local-db", "public-grpc-acme"):
            for ip_range in ("", "nonsense"):
                with self.subTest(profiles=profiles, ip_range=ip_range):
                    done = self.guard(
                        **pinned, COMPOSE_PROFILES=profiles, NEST_GRPC_ORIGIN_IP_RANGE=ip_range
                    )
                    self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_guard_image_is_a_literal_digest_no_setting_changes(self):
        """Review of #469 (P2): the guard never runs on an image a deployment
        setting chooses, which could be the very image under check."""
        guard = self.services["image-guard"]
        self.assertRegex(guard["image"], r"^[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}$")
        self.assertNotIn("$", guard["image"])
        images = load("deploy_images", SCRIPT)
        text = (ROOT / "compose.dokploy.yaml").read_text()
        literal = guard["image"]
        for replacement in (
            "${NEST_TAILSCALE_IMAGE:-" + literal + "}",
            "tailscale/tailscale:v1.104.4",
            "tailscale/tailscale@sha256:abc",
            "${NEST_GUARD_IMAGE}",
        ):
            with self.subTest(replacement), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "compose.dokploy.yaml"
                path.write_text(text.replace(f"image: {literal}\n", f"image: {replacement}\n", 1))
                problems = images.check([path])
                self.assertTrue(
                    any("image-guard: image must be a literal" in x for x in problems), problems
                )

    def test_check_requires_the_guard_and_rejects_include(self):
        images = load("deploy_images", SCRIPT)
        text = (ROOT / "compose.dokploy.yaml").read_text()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compose.dokploy.yaml"
            path.write_text("include:\n  - other.yaml\n" + text)
            self.assertTrue(any("include" in x for x in images.check([path])))
            path.write_text(
                text.replace(
                    "      image-guard:\n        condition: service_completed_successfully\n", "", 1
                )
            )
            self.assertTrue(any("image-guard" in x for x in images.check([path])))


@requires_repository
class RenderedAndRecordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = load("deploy_images", SCRIPT)

    def test_the_rendered_config_builds_nothing_and_needs_digests(self):
        pinned = {"image": "ghcr.io/cerulean-works/nest-controller@" + DIGEST}
        self.assertEqual(self.images.check_rendered({"services": {"controller": pinned}}, True), [])
        unset = {"image": "nest-image-not-set.invalid/nest-controller@sha256:" + "0" * 64}
        cases = {
            "builds": {"image": pinned["image"], "build": {"context": "."}},
            "tag": {"image": "nest-controller:main"},
            "unset": unset,
        }
        for name, service in cases.items():
            with self.subTest(name):
                problems = self.images.check_rendered({"services": {"controller": service}}, True)
                self.assertTrue(problems, name)
        # Without --require-digests (the dev override), only a build is a problem.
        self.assertEqual(self.images.check_rendered({"services": {"c": cases["tag"]}}, False), [])

    def test_resolve_expect_refuses_digests_other_than_the_record(self):
        line = "NEST_CONTROLLER_IMAGE=ghcr.io/cerulean-works/nest-controller@" + DIGEST
        other = "NEST_CONTROLLER_IMAGE=ghcr.io/cerulean-works/nest-controller@sha256:" + "cd" * 32
        real = self.images.resolve
        self.images.resolve = lambda channel, ref, verify, run=None: [line]
        try:
            with tempfile.TemporaryDirectory() as directory:
                record = Path(directory) / "nest-images-release.env"
                record.write_text(line + "\n")
                argv = ["resolve", "release", COMMIT, "--expect", str(record)]
                self.assertEqual(self.images.main(argv), 0)
                record.write_text(other + "\n")
                self.assertEqual(self.images.main(argv), 1)
        finally:
            self.images.resolve = real


@requires_repository
class WorkflowTests(unittest.TestCase):
    TEXT = WORKFLOW.read_text() if WORKFLOW.is_file() else ""
    BUILD = BUILD_IMAGE.read_text() if BUILD_IMAGE.is_file() else ""

    def test_runs_only_on_github_hosted_runners(self):
        runners = re.findall(r"(?m)^\s+runs-on: (.+)$", self.TEXT)
        self.assertTrue(runners)
        self.assertEqual(set(runners), {"ubuntu-24.04"})
        self.assertNotIn("self-hosted", self.TEXT)

    def test_checks_the_deploy_files_and_reads_the_matrix_from_the_script(self):
        self.assertIn("scripts/deploy-images.py check-rendered --require-digests", self.TEXT)
        self.assertIn("scripts/deploy-images.py matrix", self.TEXT)
        self.assertIn("jq -r '.include[].key'", self.TEXT)
        self.assertIn("scripts/run-parallel.sh scripts/build-deploy-image.sh", self.TEXT)

    def test_only_main_publishes_and_tags_only_promote(self):
        publish = self.TEXT.split("\n  publish:\n", 1)[1].split("\n  record:\n", 1)[0]
        self.assertIn("github.event_name == 'push' && github.ref == 'refs/heads/main'", publish)
        self.assertIn("packages: write", publish)
        build = self.TEXT.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0]
        self.assertNotIn("packages: write", build)
        self.assertNotIn("secrets.", build)
        promote = self.TEXT.split("\n  promote:\n", 1)[1]
        self.assertIn("resolve release", promote)
        self.assertIn("--verify", promote)
        self.assertNotIn("buildx build", promote)
        self.assertLess(
            promote.index("deploy-images.py version-tag"), promote.index("publish-runtime-tag.sh")
        )
        self.assertIn('--label "works.cerulean.nest.channel=$CHANNELS"', self.BUILD)
        self.assertIn('--label "org.opencontainers.image.revision=$GITHUB_SHA"', self.BUILD)
        # Immutable tags, through the script that refuses to move one.
        self.assertNotIn("--move", self.TEXT)
        self.assertIn("scripts/publish-runtime-tag.sh", publish)

    def test_the_release_starts_it_on_its_tag(self):
        release = (ROOT / ".github" / "workflows" / "release.yml").read_text()
        (tags,) = re.findall(r"(?m)^  TAG_WORKFLOWS: (.+)$", release)
        self.assertIn("deploy-images.yml", tags.split())


@requires_repository
class ImagePinningCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doctor = load("nest_deploy_doctor_images", DOCTOR)

    def test_every_referenced_image_is_checked_whatever_the_profiles(self):
        """Review of #469 (P2): no profile selector can hide an image."""
        pinned = {
            name: f"ghcr.io/cerulean-works/x{i}@" + DIGEST
            for i, (name, _) in enumerate(self.doctor.DEPLOY_IMAGES)
        }
        self.assertEqual(self.doctor.image_pinning_check(pinned).status, "PASS")
        values = {**pinned, "NEST_GRPC_GATEWAY_IMAGE": "x/gw:main-" + COMMIT}
        del values["NEST_POSTGRES_TLS_IMAGE"]
        for profiles in ("", "*", "local-db", "unknown-profile"):
            with self.subTest(profiles=profiles):
                check = self.doctor.image_pinning_check({**values, "COMPOSE_PROFILES": profiles})
                self.assertEqual(check.status, "FAIL")
                self.assertIn("NEST_GRPC_GATEWAY_IMAGE=x/gw:main-", check.detail)
                self.assertIn("NEST_POSTGRES_TLS_IMAGE (unset", check.detail)
        check = self.doctor.image_pinning_check({**pinned, "NEST_POSTGRES_IMAGE": "postgres:17"})
        self.assertEqual(check.status, "FAIL")
        self.assertEqual(self.doctor.image_pinning_check({}).status, "FAIL")
        # The deploy file's own fail-closed default counts as unset.
        default = {**pinned, "NEST_CONTROLLER_IMAGE": self.doctor.DEFAULT_CONTROLLER_IMAGE}
        self.assertIn("unset", self.doctor.image_pinning_check(default).detail)
        # A development host that builds tags may downgrade it.
        check = self.doctor.image_pinning_check(values, allow_unpinned=True)
        self.assertEqual(check.status, "WARN")

    def test_every_env_example_can_pass_the_image_checks(self):
        """Review of #469 (P2): each documented deployment environment sets every
        image line and NEST_DEPLOY_CHANNEL, which preflight requires."""
        required = {name for name, _ in self.doctor.DEPLOY_IMAGES} | {"NEST_DEPLOY_CHANNEL"}
        dokploy = (ROOT / "docs/source/dokploy.md").read_text()
        block = dokploy.split("### Environment values", 1)[1].split("```ini", 1)[1]
        block = block.split("```", 1)[0]
        sources = {
            "docs/source/dokploy.md": block,
            "deploy/environments/main.env.example": (
                ROOT / "deploy/environments/main.env.example"
            ).read_text(),
            "deploy/environments/release.env.example": (
                ROOT / "deploy/environments/release.env.example"
            ).read_text(),
        }
        for name, text in sources.items():
            with self.subTest(name):
                keys = set(re.findall(r"(?m)^(NEST_\w+)=", text))
                self.assertLessEqual(required, keys, sorted(required - keys))
                channel = re.search(r"(?m)^NEST_DEPLOY_CHANNEL='(\w+)'", text)
                assert channel is not None
                self.assertIn(channel.group(1), self.doctor.CHANNELS)
                # Every line is the KEY=VALUE form preflight accepts.
                for line in text.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        self.assertIsNotNone(self.doctor.ENV_FILE_LINE.fullmatch(line), line)

    def test_the_doctor_knows_every_image_the_deploy_file_references(self):
        """The doctor's image lists are every `${NEST_*_IMAGE:-...}` the deploy file
        uses, in any profile, so a new image cannot go unchecked."""
        import yaml

        services = yaml.safe_load((ROOT / "compose.dokploy.yaml").read_text())["services"]
        referenced = set()
        for service in services.values():
            referenced |= set(re.findall(r"\$\{(NEST_\w+_IMAGE):-", str(service.get("image", ""))))
        known = {name for name, _ in self.doctor.DEPLOY_IMAGES} | {
            name for name, _ in self.doctor.UPSTREAM_IMAGES
        }
        self.assertEqual(referenced, known)


REVISION_IMAGES = {
    "NEST_CONTROLLER_IMAGE": "ghcr.io/cerulean-works/nest-controller@" + DIGEST,
    "NEST_POSTGRES_TLS_IMAGE": "ghcr.io/cerulean-works/nest-postgres-tls@sha256:" + "ce" * 32,
    "NEST_GRPC_GATEWAY_IMAGE": "ghcr.io/cerulean-works/nest-grpc-gateway@sha256:" + "cd" * 32,
    "NEST_GRPC_CERTIFICATES_IMAGE": "ghcr.io/cerulean-works/nest-grpc-certificates@sha256:"
    + "cf" * 32,
}


def compose_works() -> bool:
    """`docker compose config` needs the Compose plugin, not a daemon."""
    if not shutil.which("docker"):
        return False
    done = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    return done.returncode == 0


@requires_repository
class ComposeConfigCheckTests(unittest.TestCase):
    """Commander ruling on #469 (issuecomment-7925778401): preflight compares what
    `docker compose config` renders with what the doctor read, so any syntax the
    two read differently fails, whatever the doctor's own grammar accepts."""

    @classmethod
    def setUpClass(cls):
        cls.doctor = load("nest_deploy_doctor_compose", DOCTOR)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        shutil.copy(ROOT / "compose.dokploy.yaml", self.dir / "compose.dokploy.yaml")
        self.env_file = self.dir / ".env"
        self.env_file.write_text("")
        # As Compose renders the override: an unset upstream setting is "".
        self.settings = {
            **REVISION_IMAGES,
            "NEST_POSTGRES_IMAGE": "",
            "NEST_TAILSCALE_IMAGE": "",
            "NEST_DEPLOY_CHANNEL": "main",
        }

    def services(self, settings=None):
        """Every service of the deploy file on the image the settings give it."""
        settings = self.settings if settings is None else settings
        return {
            name: {"image": (settings.get(variable) or default) if variable else default}
            for name, (variable, default) in self.doctor.compose_services(
                (ROOT / "compose.dokploy.yaml").read_text()
            ).items()
        }

    def stub(
        self,
        settings=None,
        services=None,
        returncode=0,
        missing=False,
        body=None,
        stderr="config failed",
    ):
        def run(argv):
            if missing:
                raise self.doctor.DockerError(
                    "docker is not installed", reason="docker is not installed"
                )
            self.calls.append(argv)
            self.assertIn("--env-file", argv)
            rendered = {
                "x-nest-settings": self.settings if settings is None else settings,
                "services": self.services(settings) if services is None else services,
            }
            out = json.dumps(rendered) if body is None else body
            return self.doctor.Result(returncode, out, stderr)

        self.calls = []
        return self.doctor.Docker(run=run)

    def check(self, docker, deploy=True, images=None, env_file=None):
        return self.doctor.compose_config_check(
            dict(REVISION_IMAGES) if images is None else images,
            "main",
            str(self.env_file) if env_file is None else env_file,
            "nest",
            docker,
            deploy,
        )

    def test_the_services_read_match_a_yaml_parse(self):
        import yaml

        parsed = yaml.safe_load((ROOT / "compose.dokploy.yaml").read_text())["services"]
        read = self.doctor.compose_services((ROOT / "compose.dokploy.yaml").read_text())
        self.assertEqual(set(read), set(parsed))
        for name, (variable, default) in read.items():
            with self.subTest(name):
                image = parsed[name]["image"]
                if variable:
                    self.assertEqual(image, f"${{{variable}:-{default}}}")
                else:
                    self.assertEqual(image, default)

    def test_a_matching_rendering_passes(self):
        check = self.check(self.stub())
        self.assertEqual(check.status, "PASS", check.detail)

    def test_compose_runs_without_the_shells_settings(self):
        """Review of #469 (wayne-cerulean 6448418924, lkw50197 6448463446): Compose
        lets the shell win over --env-file, and Dokploy deploys the file alone."""
        with mock.patch.dict(
            os.environ, {"NEST_CONTROLLER_IMAGE": "x", "COMPOSE_PROFILES": "*", "OTHER": "y"}
        ):
            self.check(self.stub())
        argv = self.calls[0]
        self.assertEqual(argv[0], "env")
        unset = {argv[i + 1] for i, arg in enumerate(argv) if arg == "-u"}
        self.assertLessEqual({"NEST_CONTROLLER_IMAGE", "COMPOSE_PROFILES"}, unset)
        self.assertNotIn("OTHER", unset)

    def test_a_missing_added_or_misimaged_service_fails(self):
        """Review of #469 (P2): every service of the deploy file, each on its own
        expected image, not membership in a global set."""
        full = self.services()
        gateway = REVISION_IMAGES["NEST_GRPC_GATEWAY_IMAGE"]
        cases = {
            "no services": {},
            "no controller": {k: v for k, v in full.items() if k != "controller"},
            "only the guard": {"image-guard": full["image-guard"]},
            "an extra service": {**full, "extra": {"image": gateway}},
            "migrate on the gateway's image": {**full, "migrate": {"image": gateway}},
            "a service with no image": {**full, "controller": {}},
        }
        for name, services in cases.items():
            with self.subTest(name):
                check = self.check(self.stub(services=services))
                self.assertEqual(check.status, "FAIL", check.detail)

    def test_a_setting_missing_or_not_a_string_fails(self):
        """Review of #469 (lkw50197, 6448635632): every service correct, only one
        rendered setting missing or of another type."""
        for name in ("NEST_TAILSCALE_IMAGE", "NEST_POSTGRES_IMAGE", "NEST_DEPLOY_CHANNEL"):
            missing = {k: v for k, v in self.settings.items() if k != name}
            cases: dict[str, dict[str, object]] = {"missing": dict(missing)}
            cases |= {
                repr(value): {**self.settings, name: value} for value in (None, False, 0, [], {})
            }
            for case, settings in cases.items():
                with self.subTest(name=name, case=case):
                    check = self.check(self.stub(settings, services=self.services()))
                    self.assertEqual(check.status, "FAIL", check.detail)
                    self.assertIn(name, check.detail)

    def test_output_of_another_shape_fails(self):
        bodies = {
            "not JSON": "services: {}",
            "truncated": '{"services": ',
            "null": "null",
            "a list": "[]",
            "settings a list": json.dumps({"x-nest-settings": [], "services": {}}),
            "services a list": json.dumps({"x-nest-settings": {}, "services": []}),
            "a service a list": json.dumps({"x-nest-settings": {}, "services": {"c": []}}),
        }
        for name, body in bodies.items():
            with self.subTest(name):
                check = self.check(self.stub(body=body))
                self.assertEqual(check.status, "FAIL", check.detail)

    def test_a_different_rendering_fails(self):
        stale = "ghcr.io/cerulean-works/nest-controller@sha256:" + "0" * 64
        cases = {
            "another Controller": {**self.settings, "NEST_CONTROLLER_IMAGE": stale},
            "an upstream image the doctor did not read": {
                **self.settings,
                "NEST_POSTGRES_IMAGE": "postgres:latest",
            },
            "another channel": {**self.settings, "NEST_DEPLOY_CHANNEL": "release"},
        }
        for name, settings in cases.items():
            with self.subTest(name):
                check = self.check(self.stub(settings))
                self.assertEqual(check.status, "FAIL", check.detail)
        unchecked = self.check(
            self.stub(services={**self.services(), "controller": {"image": stale}})
        )
        self.assertEqual(unchecked.status, "FAIL", unchecked.detail)
        self.assertIn(f"service controller renders image {stale}", unchecked.detail)

    def test_no_compose_or_a_failing_config_fails_in_deploy_mode(self):
        for name, docker in {
            "Compose missing": self.stub(missing=True),
            "config failing": self.stub(returncode=1),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.check(docker).status, "FAIL")
                self.assertEqual(self.check(docker, deploy=False).status, "WARN")

    def test_a_failed_config_names_step_exit_code_and_safe_command(self):
        canary = "compose-config-canary-" + "7" * 12
        check = self.check(self.stub(returncode=7, stderr=f"error at line 2: {canary}\n"))
        self.assertEqual(check.status, "FAIL")
        self.assertIn("docker compose config failed: exit code 7;", check.detail)
        self.assertIn("its message is not shown", check.detail)
        self.assertIn("can quote the env file and must not be shared", check.detail)
        self.assertIn("run it by hand to see why: printf ", check.detail)
        self.assertIn("-p nest ", check.detail)
        self.assertIn(f"-f - --env-file {self.env_file}", check.detail)
        self.assertIn("--profile '*' config --quiet", check.detail)
        self.assertNotIn("nest-settings.yaml", check.detail)
        self.assertNotIn(canary, check.detail)
        # Compose's line number is kept with the file, and gives no command.
        line = self.check(
            self.stub(
                returncode=1,
                stderr=f"failed to read {self.env_file}: line 2: BAD={canary}\n",
            )
        )
        self.assertIn(f"cannot read {self.env_file} at line 2", line.detail)
        self.assertIn("exit code 1", line.detail)
        self.assertNotIn("run it by hand", line.detail)
        self.assertNotIn(canary, line.detail)

    def test_a_line_diagnostic_uses_only_the_env_file_path_of_the_call(self):
        canary = "compose-line-canary-" + "6" * 12
        line = self.check(
            self.stub(
                returncode=1,
                stderr=f"failed to read {self.env_file}: line 2: BAD={canary}\n",
            )
        )
        self.assertIn(f"cannot read {self.env_file} at line 2", line.detail)
        self.assertNotIn(canary, line.detail)

        # Real Compose v5.8.1 starts the diagnostic with `failed to read ...`; a
        # different or quoted file name, or any prefix, gets the general text.
        for label, stderr in (
            (
                "another file name",
                f"failed to read /srv/{canary}.env: line 7: BAD={canary}\n",
            ),
            (
                "prefix before failed to read",
                f"validating config: failed to read {self.env_file}: line 7: BAD={canary}\n",
            ),
            (
                "quoted diagnostic with a canary",
                f'quotes "failed to read {canary}: line 7:" here\n',
            ),
        ):
            with self.subTest(label):
                hidden = self.check(self.stub(returncode=1, stderr=stderr))
                self.assertEqual(hidden.status, "FAIL")
                self.assertNotIn(canary, hidden.detail)
                self.assertNotIn("cannot read", hidden.detail)
                self.assertNotIn("at line", hidden.detail)
                self.assertIn("its message is not shown", hidden.detail)
                self.assertIn("can quote the env file and must not be shared", hidden.detail)
                self.assertIn("run it by hand to see why: printf ", hidden.detail)

    def test_a_relative_env_file_still_reports_the_line_without_composes_text(self):
        canary = "compose-relative-canary-" + "5" * 12
        with contextlib.chdir(self.dir):
            line = self.check(
                self.stub(
                    returncode=1,
                    stderr=f"failed to read {self.env_file}: line 2: BAD={canary}\n",
                ),
                env_file=".env",
            )
        self.assertEqual(line.status, "FAIL")
        self.assertIn("cannot read .env at line 2", line.detail)
        self.assertNotIn(str(self.env_file), line.detail)
        self.assertNotIn(canary, line.detail)
        self.assertNotIn("run it by hand", line.detail)

    def test_hand_run_cuts_only_the_config_format_json_ending(self):
        hint = self.doctor.compose_hand_run(
            [
                "env",
                "-u",
                "NEST_X",
                "docker",
                "compose",
                "-p",
                "config",
                "-f",
                "/srv/app/compose.dokploy.yaml",
                "--env-file",
                "config",
                "--profile",
                "*",
                "config",
                "--format",
                "json",
            ]
        )
        self.assertIn("-p config ", hint)
        self.assertIn("--env-file config ", hint)
        self.assertIn("--profile '*' config --quiet", hint)
        self.assertNotIn("--format", hint)
        self.assertNotIn("json", hint)

    def test_a_config_that_could_not_run_names_the_safe_command(self):
        canary = "compose-run-canary-" + "8" * 12

        def missing(argv):
            raise self.doctor.DockerError(
                "docker is not installed", reason="docker is not installed"
            )

        check = self.check(self.doctor.Docker(run=missing))
        self.assertEqual(check.status, "FAIL")
        self.assertIn("docker compose config failed: docker is not installed;", check.detail)
        self.assertIn("can quote the env file and must not be shared", check.detail)
        self.assertIn("run it by hand to see why: printf ", check.detail)
        self.assertIn("config --quiet", check.detail)

        def timeout(argv):
            raise self.doctor.DockerError("no answer in 30 s", reason="no answer in 30 s")

        check = self.check(self.doctor.Docker(run=timeout))
        self.assertEqual(check.status, "FAIL")
        self.assertIn("docker compose config failed: no answer in 30 s;", check.detail)
        self.assertIn("run it by hand to see why: printf ", check.detail)

        def broken(argv):
            raise self.doctor.DockerError(canary)

        check = self.check(self.doctor.Docker(run=broken))
        self.assertEqual(check.status, "FAIL")
        self.assertIn("docker compose config failed;", check.detail)
        self.assertIn("run it by hand to see why: printf ", check.detail)
        self.assertNotIn(canary, check.detail)

    def test_exit_126_means_docker_cannot_run_and_127_means_not_installed(self):
        canary = "compose-exit-canary-" + "9" * 12
        for code, reason, wrong in (
            (126, "docker cannot be run", "docker is not installed"),
            (127, "docker is not installed", "docker cannot be run"),
        ):
            with self.subTest(code=code):
                check = self.check(self.stub(returncode=code, stderr=canary))
                self.assertEqual(check.status, "FAIL")
                self.assertIn(f"docker compose config failed: exit code {code};", check.detail)
                self.assertIn(reason, check.detail)
                self.assertNotIn(wrong, check.detail)
                self.assertIn("its message is not shown", check.detail)
                self.assertIn("can quote the env file and must not be shared", check.detail)
                self.assertIn("run it by hand to see why: printf ", check.detail)
                self.assertNotIn(canary, check.detail)

    def test_a_hint_keeps_a_path_and_project_name_with_shell_characters(self):
        tricky = "nest dir ;$'\"quoted"
        directory = self.dir / tricky
        directory.mkdir()
        shutil.copy(ROOT / "compose.dokploy.yaml", directory / "compose.dokploy.yaml")
        env_file = directory / ".env"
        env_file.write_text("")
        project = "proj ;$'\"quoted"
        check = self.doctor.compose_config_check(
            dict(REVISION_IMAGES),
            "main",
            str(env_file),
            project,
            self.doctor.Docker(run=lambda argv: self.doctor.Result(1, "", "failed")),
            True,
            {},
        )
        self.assertEqual(check.status, "FAIL")
        prefix = "run it by hand to see why: "
        self.assertIn(prefix, check.detail)
        hint = check.detail.split(prefix, 1)[1]
        with tempfile.TemporaryDirectory() as bin_dir:
            program = Path(bin_dir) / "docker"
            program.write_text('#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg"; done\n')
            program.chmod(0o755)
            done = subprocess.run(
                hint,
                shell=True,
                executable="/bin/sh",
                env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        args = done.stdout.splitlines()
        self.assertIn(project, args)
        self.assertEqual(args[args.index("-p") + 1], project)
        self.assertIn(str(env_file), args)
        self.assertEqual(args[args.index("--env-file") + 1], str(env_file))
        self.assertIn(str(directory / "compose.dokploy.yaml"), args)
        self.assertIn("-f", args)
        self.assertEqual(args[args.index("-f") + 1], str(directory / "compose.dokploy.yaml"))
        self.assertIn("-", args)
        self.assertTrue(hint.startswith("printf "))

    @unittest.skipUnless(compose_works(), "needs the docker compose plugin")
    def test_real_compose_hint_matches_the_doctor_call_without_a_range(self):
        """The hand-run hint printed after a failed config is the call that failed:
        with no NEST_GRPC_ORIGIN_IP_RANGE in the env file, it has the doctor call's
        exit status, for profiles that include public-grpc as well as none, and a
        shell-only range is unset by both."""
        self.env_file.write_text(
            "NEST_DEPLOY_CHANNEL=main\n" + "".join(f"{k}={v}\n" for k, v in REVISION_IMAGES.items())
        )
        base = self.env_file.read_text()
        cases = (
            ("no profiles", "", {}),
            ("public-grpc", "COMPOSE_PROFILES=public-grpc\n", {}),
            (
                "a shell-only range",
                "",
                {"NEST_GRPC_ORIGIN_IP_RANGE": "10.253.250.8/29"},
            ),
        )
        for label, profile_line, shell in cases:
            with self.subTest(label):
                self.env_file.write_text(base + profile_line)
                with mock.patch.dict(os.environ, shell, clear=False):
                    if not shell:
                        os.environ.pop("NEST_GRPC_ORIGIN_IP_RANGE", None)
                    codes = []

                    def run(argv, codes=codes):
                        result = self.doctor.run_command(argv)
                        codes.append(result.returncode)
                        # Make the doctor print the hint the failed call would print.
                        return self.doctor.Result(1, "", "failed")

                    check = self.doctor.compose_config_check(
                        dict(REVISION_IMAGES),
                        "main",
                        str(self.env_file),
                        "nest",
                        self.doctor.Docker(run=run),
                        True,
                        shell,
                    )
                    self.assertEqual(codes[0], 0, check.detail)
                    self.assertIn("run it by hand to see why: printf ", check.detail)
                    hint = check.detail.split("run it by hand to see why: ", 1)[1]
                    if shell:
                        self.assertIn("env -u", hint)
                        self.assertIn("NEST_GRPC_ORIGIN_IP_RANGE", hint)
                    done = subprocess.run(
                        hint, shell=True, capture_output=True, text=True, check=False
                    )
                    self.assertEqual(done.returncode, codes[0], hint + "\n" + done.stderr)

    @unittest.skipUnless(compose_works(), "needs the docker compose plugin")
    def test_real_compose_catches_a_value_the_doctor_reads_differently(self):
        """The escaped-quote repro (wayne-cerulean, 6448204013), checked by Compose
        itself rather than the doctor's grammar: the doctor's reading is the hidden
        approved digest; Compose renders the stale one."""
        approved = REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]
        stale = "ghcr.io/cerulean-works/nest-controller@sha256:" + "0" * 64
        others = "".join(
            f"{k}={v}\n" for k, v in REVISION_IMAGES.items() if k != "NEST_CONTROLLER_IMAGE"
        )
        docker = self.doctor.Docker()
        self.env_file.write_text(
            f"NEST_DEPLOY_CHANNEL=main\n{others}NEST_CONTROLLER_IMAGE={approved}\n"
        )
        self.assertEqual(self.check(docker).status, "PASS", self.check(docker).detail)
        self.env_file.write_text(
            f"NEST_DEPLOY_CHANNEL=main\n{others}NEST_CONTROLLER_IMAGE={stale}\n"
            f"NEST_X='a\\'\nNEST_CONTROLLER_IMAGE={approved}\nY=b'\n"
        )
        check = self.check(docker)
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertIn(stale, check.detail)
        # A shell exporting the approved digest and channel must not mask it
        # (review of #469, wayne-cerulean 6448418924).
        with mock.patch.dict(
            os.environ, {"NEST_CONTROLLER_IMAGE": approved, "NEST_DEPLOY_CHANNEL": "main"}
        ):
            check = self.check(docker)
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertIn(stale, check.detail)


@requires_repository
class ImageRevisionCheckTests(unittest.TestCase):
    """Review of #469 (P2): the deployed checkout and the Controller digest are one
    revision (the same commit, or the same tree for a `release` merge)."""

    @classmethod
    def setUpClass(cls):
        cls.doctor = load("nest_deploy_doctor_revision", DOCTOR)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git = [
            "git",
            "-C",
            str(self.repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
        ]
        self.git = lambda *a: subprocess.run(
            [*git, *a], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.git("init", "-q")
        (self.repo / "compose.dokploy.yaml").write_text("services: {}\n")
        self.git("add", ".")
        self.git("commit", "-qm", "one")
        self.first = self.git("rev-parse", "HEAD")
        (self.repo / ".env").write_text("")
        self.env_file = str(self.repo / ".env")
        self.image = "ghcr.io/cerulean-works/nest-controller@" + DIGEST

    def fake(self, revisions, readable=True, channels=None):
        """A docker whose `image inspect` answers each image's revision and channel
        labels (by default the Controller built for release, the others for both)."""
        if channels is None:
            channels = {image: "main release" for image in REVISION_IMAGES.values()}
            channels[REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]] = "release"

        def run(argv):
            R = self.doctor.Result
            if argv[:3] == ["docker", "image", "inspect"] and readable:
                labels = {}
                if revisions.get(argv[-1]) is not None:
                    labels["org.opencontainers.image.revision"] = revisions[argv[-1]]
                if channels.get(argv[-1]) is not None:
                    labels["works.cerulean.nest.channel"] = channels[argv[-1]]
                return R(0, json.dumps(labels))
            return R(1, "", "Error: No such image")

        return self.doctor.Docker(run=run)

    def declare(self, channel, line=None):
        """Writes the deployment's env file: `NEST_DEPLOY_CHANNEL=<channel>`, the
        given raw line, or no channel line for `None`."""
        if line is None and channel is not None:
            line = f"NEST_DEPLOY_CHANNEL='{channel}'"
        Path(self.env_file).write_text("" if line is None else line + "\n")

    def check(
        self,
        revision,
        *,
        readable=True,
        gateway=None,
        allow=False,
        env=True,
        channel=None,
        declared="release",
        channels=None,
    ):
        values = dict(REVISION_IMAGES)
        self.declare(declared)
        revisions = {image: revision for image in REVISION_IMAGES.values()}
        if gateway is not None:
            revisions[values["NEST_GRPC_GATEWAY_IMAGE"]] = gateway
        return self.doctor.image_revision_check(
            values,
            self.fake(revisions, readable, channels),
            self.env_file if env else None,
            allow,
            channel,
        )

    def test_each_image_must_be_built_for_the_deploying_channel(self):
        """Commander ruling on #469 (issuecomment-7902397904): the channel label of
        every Nest image must name the deploying environment's channel."""
        controller = REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]
        gateway = REVISION_IMAGES["NEST_GRPC_GATEWAY_IMAGE"]
        others = {image: "main release" for image in REVISION_IMAGES.values()}
        both = {**others, controller: "release"}
        self.assertEqual(self.check(self.first, channels=both).status, "PASS")
        main_on_main = {**others, controller: "main"}
        self.assertEqual(
            self.check(self.first, declared="main", channels=main_on_main).status, "PASS"
        )
        self.assertEqual(self.check(self.first, channel="release", channels=both).status, "PASS")
        cases = {
            "a main-channel Controller on Release": ("release", main_on_main, "Controller"),
            "a release-channel Controller on Main": ("main", both, "Controller"),
            "a main-only gateway on Release": ("release", {**both, gateway: "main"}, "gateway"),
            "a Controller with no channel": (
                "release",
                {k: v for k, v in both.items() if k != controller},
                "no channel",
            ),
            "a gateway with no channel": (
                "release",
                {k: v for k, v in both.items() if k != gateway},
                "no channel",
            ),
        }
        for name, (declared, channels, _) in cases.items():
            with self.subTest(name):
                check = self.check(self.first, declared=declared, channels=channels)
                self.assertEqual(check.status, "FAIL", check.detail)
        detail = self.check(self.first, declared="release", channels=main_on_main).detail
        self.assertIn("NEST_CONTROLLER_IMAGE was built for main, not for this release", detail)

    def test_unreadable_labels_report_both_inspect_calls_without_docker_text(self):
        canary = "labels-inspect-canary-b41e"
        image = REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]
        self.declare("release")

        def failing(argv):
            return self.doctor.Result(7, canary, f"Error: {canary}")

        check = self.doctor.image_revision_check(
            dict(REVISION_IMAGES),
            self.doctor.Docker(run=failing),
            self.env_file,
            False,
            None,
            {},
        )
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertIn("could not read its labels", check.detail)
        self.assertIn("docker image inspect failed: exit code 7", check.detail)
        self.assertIn(
            "run it by hand to see why: docker image inspect --format '{{json .Config.Labels}}' "
            f"{image} >/dev/null",
            check.detail,
        )
        self.assertIn("docker buildx imagetools failed: exit code 7", check.detail)
        self.assertIn(
            "run it by hand to see why: docker buildx imagetools inspect "
            f"{image} --format '{{{{json .Image}}}}' >/dev/null",
            check.detail,
        )
        self.assertNotIn(canary, check.detail)

    def test_unusable_exit_zero_answers_report_both_calls_without_an_exit_code(self):
        canary = "labels-unusable-canary-6f3c"
        image = REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]
        self.declare("release")

        def unusable(argv):
            return self.doctor.Result(0, f"not json {canary}", canary)

        check = self.doctor.image_revision_check(
            dict(REVISION_IMAGES),
            self.doctor.Docker(run=unusable),
            self.env_file,
            False,
            None,
            {},
        )
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertIn("could not read its labels", check.detail)
        self.assertIn("docker image inspect failed: unusable answer", check.detail)
        self.assertIn("docker buildx imagetools failed: unusable answer", check.detail)
        self.assertNotIn("unexpected answer", check.detail)
        self.assertNotIn("exit code", check.detail)
        self.assertIn(
            "run it by hand to see why: docker image inspect --format '{{json .Config.Labels}}' "
            f"{image} >/dev/null",
            check.detail,
        )
        self.assertIn(
            "run it by hand to see why: docker buildx imagetools inspect "
            f"{image} --format '{{{{json .Image}}}}' >/dev/null",
            check.detail,
        )
        self.assertNotIn(canary, check.detail)
        self.assertNotIn("not json", check.detail)

    def test_the_deployment_declares_its_channel(self):
        """Review of #469 (P2): the channel comes from the deployment's own
        environment, not only from the operator's flag."""
        controller = REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]
        main_images = {image: "main release" for image in REVISION_IMAGES.values()}
        main_images[controller] = "main"
        # An env without a channel, or with an unknown one, fails.
        for declared in (None, "", "staging"):
            with self.subTest(declared=declared):
                check = self.check(self.first, declared=declared)
                self.assertEqual(check.status, "FAIL", check.detail)
                self.assertIn("NEST_DEPLOY_CHANNEL", check.detail)
        # The env's channel and --channel disagree.
        check = self.check(self.first, declared="release", channel="main", channels=main_images)
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertIn("disagrees", check.detail)
        # A Release env checked as Main, with Main's images: still refused.
        check = self.check(self.first, declared="release", channel="main", channels=main_images)
        self.assertEqual(check.status, "FAIL")
        check = self.check(self.first, declared="release", channels=main_images)
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertEqual(self.check(self.first, declared=None, allow=True).status, "WARN")

    def test_the_channel_is_read_from_the_env_file_alone(self):
        """Review of #469 (P2, Commander guidance issuecomment-7902677849): Dokploy
        deploys from the env file, so neither the merged settings nor the shell may
        stand in for its NEST_DEPLOY_CHANNEL."""
        controller = REVISION_IMAGES["NEST_CONTROLLER_IMAGE"]
        main_images = {image: "main release" for image in REVISION_IMAGES.values()}
        main_images[controller] = "main"
        docker = self.fake(
            {image: self.first for image in REVISION_IMAGES.values()}, True, main_images
        )

        def check(line, shell=None, values_channel=None, channel=None):
            self.declare(None, line)
            values = dict(REVISION_IMAGES)
            if values_channel is not None:
                values["NEST_DEPLOY_CHANNEL"] = values_channel
            environ = {} if shell is None else {"NEST_DEPLOY_CHANNEL": shell}
            return self.doctor.image_revision_check(
                values, docker, self.env_file, False, channel, environ
            )

        self.assertNotIn("NEST_DEPLOY_CHANNEL", self.doctor.SETTINGS)
        refused = {
            "a Release file, a main shell": ("NEST_DEPLOY_CHANNEL='release'", "main", "disagrees"),
            "no line, a main shell": (None, "main", "does not declare"),
            "no line, main in the merged settings": (None, None, "does not declare"),
            "an unknown value, a main shell": ("NEST_DEPLOY_CHANNEL=staging", "main", "not main"),
            "an interpolated value, a main shell": (
                "NEST_DEPLOY_CHANNEL=${CHANNEL:-main}",
                "main",
                "contains `$`",
            ),
            "a main file, an empty shell variable": ("NEST_DEPLOY_CHANNEL='main'", "", "(empty)"),
        }
        for name, (line, shell, reason) in refused.items():
            with self.subTest(name):
                result = check(line, shell, values_channel="main")
                self.assertEqual(result.status, "FAIL", result.detail)
                self.assertIn(reason, result.detail)
        # Matching declarations pass, with or without the shell variable.
        self.assertEqual(check("NEST_DEPLOY_CHANNEL='main'").status, "PASS")
        self.assertEqual(check("NEST_DEPLOY_CHANNEL=main", "main", channel="main").status, "PASS")
        unreadable = self.doctor.image_revision_check(
            dict(REVISION_IMAGES), docker, str(self.repo / "missing.env"), False, None, {}
        )
        self.assertEqual(unreadable.status, "FAIL", unreadable.detail)
        self.assertIn("cannot read", unreadable.detail)

    def test_same_commit_passes_and_another_tree_fails(self):
        self.assertEqual(self.check(self.first).status, "PASS")
        (self.repo / "compose.dokploy.yaml").write_text("services: {changed: {}}\n")
        self.git("commit", "-qam", "two")
        check = self.check(self.first)
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertIn(self.first[:12], check.detail)

    def test_a_release_merge_with_the_same_tree_passes(self):
        self.git("commit", "-q", "--allow-empty", "-m", "merge-like, same tree")
        self.assertEqual(self.check(self.first).status, "PASS")

    def test_every_referenced_image_is_checked_whatever_the_profiles(self):
        """Review of #469 (P2, Commander guidance issuecomment-7902677849): a correct
        Controller with another commit's gateway is not the reviewed set, and no
        profile selector, `*` included, changes which images are checked."""
        (self.repo / "compose.dokploy.yaml").write_text("services: {changed: {}}\n")
        self.git("commit", "-qam", "two")
        head = self.git("rev-parse", "HEAD")
        for profiles in ("*", "", "public-grpc", "an-unknown-selector"):
            with self.subTest(profiles=profiles):
                self.declare("release")
                values = {**REVISION_IMAGES, "COMPOSE_PROFILES": profiles}
                revisions = {image: head for image in REVISION_IMAGES.values()}
                revisions[values["NEST_GRPC_GATEWAY_IMAGE"]] = self.first
                check = self.doctor.image_revision_check(
                    values, self.fake(revisions), self.env_file
                )
                self.assertEqual(check.status, "FAIL", check.detail)
                self.assertIn("NEST_GRPC_GATEWAY_IMAGE", check.detail)
        self.assertEqual(self.check(head).status, "PASS")

    def test_unknown_or_unreadable_evidence_fails_closed(self):
        """Review of #469 (P2): no evidence is never a pass."""
        cases = {
            "a commit the checkout lacks": self.check("a" * 40),
            "unreadable labels": self.check(self.first, readable=False),
            "no revision label": self.check(None),
            "no --env-file": self.check(self.first, env=False),
        }
        for name, check in cases.items():
            with self.subTest(name):
                self.assertEqual(check.status, "FAIL", check.detail)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        values = dict(REVISION_IMAGES)
        check = self.doctor.image_revision_check(
            values, self.fake({}), str(Path(outside.name) / ".env"), False, "release"
        )
        self.assertEqual(check.status, "FAIL", "not a Git checkout")
        self.declare("release")
        unpinned = self.doctor.image_revision_check(
            {**REVISION_IMAGES, "NEST_CONTROLLER_IMAGE": "x:main"},
            self.fake({}),
            self.env_file,
            False,
            "release",
        )
        self.assertEqual(unpinned.status, "FAIL")
        # The development escape is explicit.
        self.assertEqual(self.check(self.first, readable=False, allow=True).status, "WARN")

    def test_the_images_must_be_the_recorded_set(self):
        record = self.repo / "nest-images-main.env"
        record.write_text("\n".join(f"{k}={v}" for k, v in REVISION_IMAGES.items()) + "\n")
        bundle = self.doctor.image_bundle_check
        values = dict(REVISION_IMAGES)
        self.assertEqual(bundle(values, str(record)).status, "PASS")
        other = {**values, "NEST_GRPC_GATEWAY_IMAGE": "ghcr.io/x/nest-grpc-gateway@" + DIGEST}
        # Whatever the profiles, `*` included, every image counts.
        for profiles in ("", "*", "local-db"):
            with self.subTest(profiles=profiles):
                check = bundle({**other, "COMPOSE_PROFILES": profiles}, str(record))
                self.assertEqual(check.status, "FAIL", check.detail)
                self.assertIn("NEST_GRPC_GATEWAY_IMAGE is not the recorded digest", check.detail)
        record.write_text(f"NEST_CONTROLLER_IMAGE={values['NEST_CONTROLLER_IMAGE']}\n")
        self.assertIn("not in the record", bundle(values, str(record)).detail)
        self.assertEqual(bundle(values, None).status, "FAIL")
        self.assertEqual(bundle(values, str(self.repo / "missing.env")).status, "FAIL")
        self.assertEqual(bundle(values, None, True).status, "WARN")


if __name__ == "__main__":
    unittest.main()
