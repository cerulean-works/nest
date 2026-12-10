"""#246: no long-running Dokploy service reads files from the code checkout.

A redeploy re-clones the checkout, which replaces every directory in it. A container
the redeploy does not recreate keeps a bind mount of the old, deleted directory and
sees it empty (the gateway's health check then fails on a missing script). The gRPC
services run images with their scripts baked in, and the Tailscale sidecar writes its
reviewed Serve default itself. tests/check_shared_compose.py checks the rendered
project with Compose; these checks need only the files.
"""

import json
import re
import shlex
import unittest
from pathlib import Path

from check_shared_compose import checkout_mounts

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.dokploy.yaml"
GATEWAY = ROOT / "deploy" / "public-grpc"
FILES = ("gateway-entrypoint.sh", "publish-certificate.sh", "renew-certificate.sh")


class CheckoutMountLintTests(unittest.TestCase):
    def test_reports_bind_mounts_and_file_backed_configs_and_secrets(self):
        rendered = {
            "services": {
                "gateway": {
                    "volumes": [
                        {"type": "bind", "source": "/srv/app/deploy/x", "target": "/opt/x"},
                        {"type": "volume", "source": "certs", "target": "/certs"},
                    ]
                },
                "worker": {"volumes": [{"type": "tmpfs", "target": "/tmp"}]},
            },
            "configs": {"inline": {"content": "x"}, "from_file": {"file": "/srv/app/c"}},
            "secrets": {"env": {"environment": "TOKEN"}, "key": {"file": "/srv/app/k"}},
        }
        self.assertEqual(
            checkout_mounts(rendered),
            [
                "service gateway bind-mounts /srv/app/deploy/x at /opt/x",
                "config from_file is read from the file /srv/app/c",
                "secret key is read from the file /srv/app/k",
            ],
        )

    def test_named_volumes_inline_configs_and_environment_secrets_pass(self):
        rendered = {
            "services": {"a": {"volumes": [{"type": "volume", "source": "data"}]}, "b": {}},
            "configs": {"c": {"content": "x"}},
            "secrets": {"s": {"environment": "S"}},
        }
        self.assertEqual(checkout_mounts(rendered), [])


@unittest.skipUnless(COMPOSE.is_file() and GATEWAY.is_dir(), "needs the repository checkout")
class DokployFileTests(unittest.TestCase):
    TEXT = COMPOSE.read_text() if COMPOSE.is_file() else ""

    def test_compose_has_no_bind_mount_in_any_syntax(self):
        self.assertNotIn("type: bind", self.TEXT)
        # Short syntax from the checkout (`- ./dir:/target`). Absolute and named
        # sources, and tmpfs entries, are left to the rendered check in
        # check_shared_compose.py, which sees every resolved mount.
        self.assertNotRegex(self.TEXT, r"(?m)^\s*-\s*['\"]?\.{1,2}/[^:\s]*:")

    def test_the_image_carries_every_file_the_services_run(self):
        dockerfile = (GATEWAY / "Dockerfile").read_text()
        [copy] = [line for line in dockerfile.splitlines() if line.startswith("COPY ")]
        *sources, destination = shlex.split(copy)[1:]
        self.assertEqual(destination, "/opt/nest-grpc/")
        used = set(re.findall(r"/opt/nest-grpc/([\w.-]+)", self.TEXT))
        self.assertTrue(used, "compose.dokploy.yaml runs nothing from /opt/nest-grpc")
        # The gateway renders envoy.yaml.template from next to its script.
        self.assertLessEqual(used | {"envoy.yaml.template"}, set(sources))
        self.assertEqual(set(sources), {*FILES, "envoy.yaml.template"})
        for source in sources:
            self.assertTrue((GATEWAY / source).is_file(), source)

    def test_the_build_context_admits_only_those_files(self):
        lines = [
            line.strip()
            for line in (GATEWAY / ".dockerignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        self.assertEqual(lines[0], "**", "deny by default: no staging.env or key in the image")
        self.assertEqual(
            {line.removeprefix("!") for line in lines[1:]},
            {"Dockerfile", *FILES, "envoy.yaml.template"},
        )

    def test_the_sidecar_writes_the_reviewed_serve_default(self):
        reviewed = json.loads((ROOT / "docker" / "tailscale-serve" / "serve.json").read_text())
        [inline] = re.findall(r"printf '%s\\n' '(\{.*\})' > /run/nest-serve/serve.json", self.TEXT)
        self.assertEqual(json.loads(inline), reviewed)
        self.assertIn("export TS_SERVE_CONFIG=/run/nest-serve/serve.json", self.TEXT)
        self.assertNotIn("/etc/tailscale/serve", self.TEXT)


if __name__ == "__main__":
    unittest.main()
