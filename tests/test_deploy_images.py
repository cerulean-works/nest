"""Prebuilt, digest-pinned deploy images (#467): scripts/deploy-images.py, the
Deploy images workflow and the deployment doctor's image_pinning check."""

import hashlib
import importlib.util
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-images.py"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-images.yml"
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
        self.assertIn("image must be ${NEST_GRPC_GATEWAY_IMAGE:-...}", text)
        self.assertIn("uses extends:", text)

    def test_the_override_builds_exactly_the_published_services(self):
        import yaml

        built = yaml.safe_load((ROOT / "compose.build.yaml").read_text())["services"]
        published = {s for _, _, services, _ in self.images.IMAGES.values() for s in services}
        self.assertEqual(set(built), published)
        for name, service in built.items():
            self.assertEqual(service["pull_policy"], "build", name)
            self.assertNotIn("image", service, f"{name}: keep the deploy file's image")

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
        self.assertIn("${NEST_POSTGRES_IMAGE:-" + bases["nest-postgres-tls"] + "}", compose)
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

    def test_resolve_pins_the_registry_digest_and_verifies_provenance(self):
        calls = []
        manifest = b'{"schemaVersion": 2}'

        class Done:
            def __init__(self, stdout):
                self.stdout = stdout

        def run(argv, **kwargs):
            calls.append(argv)
            return Done(manifest if argv[0] == "skopeo" else b"")

        real = self.images.shutil.which
        self.images.shutil.which = lambda name: "/usr/bin/skopeo"
        try:
            lines = self.images.resolve("release", COMMIT, True, run=run)
        finally:
            self.images.shutil.which = real
        digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
        self.assertTrue(all(line.endswith("@" + digest) for line in lines), lines)
        inspected = [c[-1] for c in calls if c[0] == "skopeo"]
        self.assertIn(
            f"docker://ghcr.io/cerulean-works/nest-controller:release-{COMMIT}", inspected
        )
        verified = [c for c in calls if c[:3] == ["gh", "attestation", "verify"]]
        self.assertEqual(len(verified), len(self.images.IMAGES))
        self.assertIn("cerulean-works/nest/.github/workflows/deploy-images.yml", verified[0])
        self.assertIn("refs/heads/main", verified[0])

    def test_refs_are_full_commits_or_release_tags(self):
        self.assertEqual(self.images.tag_for("main", COMMIT), f"main-{COMMIT}")
        self.assertEqual(self.images.tag_for("release", "v0.1.0b2"), "v0.1.0b2")
        for channel, ref in (("main", "v0.1.0"), ("main", "main"), ("release", COMMIT[:12])):
            with self.subTest(ref=ref), self.assertRaises(SystemExit):
                self.images.tag_for(channel, ref)


@requires_repository
class WorkflowTests(unittest.TestCase):
    TEXT = WORKFLOW.read_text() if WORKFLOW.is_file() else ""

    def test_runs_only_on_github_hosted_runners(self):
        runners = re.findall(r"(?m)^\s+runs-on: (.+)$", self.TEXT)
        self.assertTrue(runners)
        self.assertEqual(set(runners), {"ubuntu-24.04"})
        self.assertNotIn("self-hosted", self.TEXT)

    def test_checks_the_deploy_files_and_reads_the_matrix_from_the_script(self):
        self.assertIn("scripts/deploy-images.py check", self.TEXT)
        self.assertIn("scripts/deploy-images.py matrix", self.TEXT)
        self.assertIn("bash tests/smoke_deploy_images.sh", self.TEXT)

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

    def test_digests_pass_and_tags_warn_for_enabled_profiles_only(self):
        pinned = "ghcr.io/cerulean-works/nest-controller@" + DIGEST
        check = self.doctor.image_pinning_check({"NEST_CONTROLLER_IMAGE": pinned}, set())
        self.assertEqual(check.status, "PASS", check.detail)
        check = self.doctor.image_pinning_check(
            {"NEST_CONTROLLER_IMAGE": pinned, "NEST_GRPC_GATEWAY_IMAGE": "x/gw:main-" + COMMIT},
            {"public-grpc", "local-db"},
        )
        self.assertEqual(check.status, "WARN")
        text = check.detail
        self.assertIn("NEST_GRPC_GATEWAY_IMAGE=x/gw:main-", text)
        self.assertIn("NEST_POSTGRES_TLS_IMAGE (unset)", text)
        self.assertNotIn("NEST_GRPC_CERTIFICATES_IMAGE", text)
        check = self.doctor.image_pinning_check({}, set())
        self.assertEqual(check.status, "WARN")


if __name__ == "__main__":
    unittest.main()
