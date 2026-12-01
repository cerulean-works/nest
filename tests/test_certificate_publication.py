"""#126 (H08/R3): atomic publication of the public gateway's certificate/key pair.

`deploy/public-grpc/renew-certificate.sh` (lego) only issues and hands a candidate to
the certificate volume's inbox; `deploy/public-grpc/publish-certificate.sh` validates
it and makes it live by renaming one `current` symlink, which Envoy's
`watched_directory` reloads through the stable `fullchain.pem`/`privkey.pem` names.

Two parts:

- The publisher alone (needs `openssl` and `flock`, as on the CI runner): refusal of
  every kind of bad candidate with the active pair kept, idempotence, the age guard,
  a run killed at each step, concurrent runs, adoption of a volume written by the
  earlier script (and going back to it), rollback, and the ACME hand-off.
- With an Envoy binary (`NEST_TEST_ENVOY`, required in CI), the real gateway
  configuration serves the published pair while verified TLS/h2 clients connect
  continuously: valid rotations become the active serial, invalid or interrupted ones
  leave the previous serial, a restart serves the active pair, and no trusted
  handshake fails. A negative control shows the harness detects the old two-rename
  publication's mismatched pair.

Only throwaway local certificates are used; no CA, DNS name or ACME server is contacted.
"""

import datetime
import json
import os
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import UTC, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from hosted_fixture import CertificateAuthority

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "deploy" / "public-grpc"
PUBLISH = GATEWAY / "publish-certificate.sh"
RENEW = GATEWAY / "renew-certificate.sh"
ENVOY = os.environ.get("NEST_TEST_ENVOY", "").strip() or shutil.which("envoy")
ENVOY_REQUIRED = os.environ.get("NEST_TEST_ENVOY_REQUIRED", "").strip() == "1"
# The Controller image's unittest run mounts tests/ without deploy/ (as for
# test_public_gateway); the repository checkout always has both.
TOOLS = PUBLISH.is_file() and all(shutil.which(t) for t in ("openssl", "flock", "sha256sum"))


def _pem_key(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def issue(
    ca: CertificateAuthority | Intermediate,
    name: str = "localhost",
    *,
    hours: float = 24,
    expired: bool = False,
    key=None,
) -> tuple[bytes, bytes, int]:
    """A chain (leaf + CA), key and serial for `name`, valid for `hours`."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(UTC)
    start, end = now - timedelta(minutes=5), now + timedelta(hours=hours)
    if expired:
        start, end = now - timedelta(days=2), now - timedelta(days=1)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(ca.certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()),
            critical=False,
        )
        .sign(ca.key, hashes.SHA256())
    )
    chain = certificate.public_bytes(serialization.Encoding.PEM) + ca.pem
    return chain, _pem_key(key), certificate.serial_number


class Intermediate:
    """
    A CA usable with issue(). Without `root`, a self-signed root that may sign one
    intermediate (the shared test CA allows none); with `root`, an intermediate under
    it, so issued chains are leaf + intermediate and clients trust only the root.
    """

    def __init__(self, root: Intermediate | None = None):
        self.key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(UTC)
        name = "Nest test intermediate" if root else "Nest test root"
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        signer = root or self
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(root.certificate.subject if root else subject)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=0 if root else 1), critical=True
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.key.public_key()),
                critical=False,
            )
            .sign(signer.key, hashes.SHA256())
        )

    @property
    def pem(self) -> bytes:
        return self.certificate.public_bytes(serialization.Encoding.PEM)


def first_pem(chain: bytes) -> bytes:
    end = b"-----END CERTIFICATE-----\n"
    return chain.split(end)[0] + end


def write_pair(directory: Path, chain: bytes, key: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "fullchain.pem").write_bytes(chain)
    (directory / "privkey.pem").write_bytes(key)
    return directory


def live_serial(certs: Path) -> int:
    return x509.load_pem_x509_certificate((certs / "fullchain.pem").read_bytes()).serial_number


def assert_consistent(test: unittest.TestCase, certs: Path) -> int:
    """The live names hold a matching pair; returns its serial."""
    certificate = x509.load_pem_x509_certificate((certs / "fullchain.pem").read_bytes())
    key = serialization.load_pem_private_key((certs / "privkey.pem").read_bytes(), None)
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    test.assertEqual(
        certificate.public_key().public_bytes(serialization.Encoding.DER, spki),
        key.public_key().public_bytes(serialization.Encoding.DER, spki),
        "the live certificate and key do not match",
    )
    return certificate.serial_number


def publisher_env(certs: Path, **extra) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "NEST_GRPC_PUBLIC_HOST": "localhost",
        "NEST_GRPC_CERT_DIR": str(certs),
        "NEST_GRPC_GATEWAY_GID": str(os.getgid()),
        "NEST_GRPC_CERT_MIN_VALIDITY": "60",
    }
    env.update(extra)
    return env


def run_publisher(certs: Path, *args: str, **extra) -> subprocess.CompletedProcess:
    # Its own session, so the test fault hook (SIGKILL to the process group) stops
    # only the publisher.
    return subprocess.run(
        ["/bin/sh", str(PUBLISH), *args],
        env=publisher_env(certs, **extra),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        start_new_session=True,
    )


@unittest.skipUnless(TOOLS, "requires deploy/public-grpc, openssl, flock and sha256sum")
class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.certs = self.work / "certs"
        self.ca = CertificateAuthority()
        self.n = 0

    def candidate(self, chain: bytes, key: bytes) -> Path:
        self.n += 1
        return write_pair(self.work / f"candidate-{self.n}", chain, key)

    def publish(self, chain: bytes, key: bytes, *extra: str, **env):
        return run_publisher(
            self.certs, "--publish", str(self.candidate(chain, key)), *extra, **env
        )

    def published(self, hours: float = 24) -> int:
        chain, key, serial = issue(self.ca, hours=hours)
        result = self.publish(chain, key)
        self.assertEqual(result.returncode, 0, result.stderr)
        return serial

    def generations(self) -> list[str]:
        return sorted(p.name for p in (self.certs / "generations").iterdir())

    def test_publication_layout_and_permissions(self):
        serial = self.published()
        self.assertEqual(os.readlink(self.certs / "fullchain.pem"), "current/fullchain.pem")
        self.assertEqual(os.readlink(self.certs / "privkey.pem"), "current/privkey.pem")
        current = os.readlink(self.certs / "current")
        self.assertTrue(current.startswith("generations/"), current)  # relative
        self.assertEqual(assert_consistent(self, self.certs), serial)
        generation = self.certs / current
        self.assertEqual(generation.stat().st_mode & 0o777, 0o750)
        self.assertEqual((generation / "privkey.pem").stat().st_mode & 0o777, 0o640)
        self.assertEqual((generation / "fullchain.pem").stat().st_mode & 0o777, 0o644)
        self.assertEqual((generation / "privkey.pem").stat().st_gid, os.getgid())
        self.assertEqual((self.certs / "inbox").stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            sorted(p.name for p in generation.iterdir()), ["fullchain.pem", "privkey.pem"]
        )
        status = run_publisher(self.certs, "--status")
        self.assertEqual(status.returncode, 0, status.stderr)
        shown = status.stdout.split("serial ")[1].split(",")[0]
        self.assertEqual(int(shown, 16), serial)
        self.assertNotIn("PRIVATE KEY", status.stdout + status.stderr)

    def test_invalid_candidates_are_refused_and_the_active_pair_kept(self):
        active = self.published()
        chain, key, _ = issue(self.ca)
        other_chain, other_key, _ = issue(self.ca)
        wrong_host, wrong_host_key, _ = issue(self.ca, "grpc.other.example")
        expired, expired_key, _ = issue(self.ca, expired=True)
        stranger = CertificateAuthority("Another CA")
        foreign, foreign_key, _ = issue(stranger)
        foreign_with_our_ca = foreign.split(b"-----END CERTIFICATE-----\n")[0] + (
            b"-----END CERTIFICATE-----\n" + self.ca.pem
        )
        loaded = serialization.load_pem_private_key(key, None)
        encrypted = loaded.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secret-passphrase"),
        )
        cases = {
            "mismatched key": (chain, other_key),
            "mismatched certificate": (other_chain, key),
            "malformed certificate": (
                b"-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----\n",
                key,
            ),
            "malformed key": (
                chain,
                b"-----BEGIN " + b"PRIVATE KEY-----\nAAAA\n-----END " + b"PRIVATE KEY-----\n",
            ),
            "truncated certificate": (chain[: len(chain) // 3], key),
            "empty files": (b"", b""),
            "another host": (wrong_host, wrong_host_key),
            "expired": (expired, expired_key),
            "chain that did not sign it": (foreign_with_our_ca, foreign_key),
            "key inside the certificate file": (chain + key, key),
            "two keys": (chain, key + other_key),
            "encrypted key": (chain, encrypted),
        }
        before = self.generations()
        for name, (bad_chain, bad_key) in cases.items():
            with self.subTest(name):
                result = self.publish(bad_chain, bad_key)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("refused the candidate", result.stderr)
                self.assertNotIn("PRIVATE KEY", result.stderr)
                self.assertEqual(assert_consistent(self, self.certs), active)
                self.assertEqual(self.generations(), before)
                self.assertEqual(list((self.certs / "generations").glob(".tmp.*")), [])
        # A trust bundle instead of the chain sent: our CA passes, another refuses.
        bundle = self.work / "roots.pem"
        bundle.write_bytes(stranger.pem)
        result = self.publish(chain, key, NEST_GRPC_CERT_TRUST=str(bundle))
        self.assertEqual(result.returncode, 1, result.stderr)
        bundle.write_bytes(self.ca.pem)
        result = self.publish(chain, key, NEST_GRPC_CERT_TRUST=str(bundle))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_republishing_the_active_pair_changes_nothing(self):
        chain, key, serial = issue(self.ca)
        self.assertEqual(self.publish(chain, key).returncode, 0)
        before = (os.readlink(self.certs / "current"), os.lstat(self.certs / "current").st_ino)
        for _ in range(3):
            result = self.publish(chain, key)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("already active", result.stderr)
        after = (os.readlink(self.certs / "current"), os.lstat(self.certs / "current").st_ino)
        self.assertEqual(before, after)
        self.assertEqual(len(self.generations()), 1)
        self.assertEqual(live_serial(self.certs), serial)

    def test_a_certificate_expiring_before_the_active_one_needs_force(self):
        active = self.published(hours=48)
        chain, key, older = issue(self.ca, hours=24)
        result = self.publish(chain, key)
        self.assertEqual(result.returncode, 1)
        self.assertIn("expires before the active certificate", result.stderr)
        self.assertEqual(live_serial(self.certs), active)
        result = self.publish(chain, key, "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), older)

    def test_a_run_killed_at_any_step_leaves_a_consistent_pair(self):
        active = self.published()
        before_commit = ("validated", "generation-written", "generation-installed", "before-switch")
        for step in before_commit:
            with self.subTest(step):
                chain, key, _ = issue(self.ca, hours=30)
                result = self.publish(chain, key, NEST_GRPC_PUBLISH_FAULT=step)
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                self.assertEqual(assert_consistent(self, self.certs), active)
        # The next run cleans what was left and publishes normally.
        chain, key, newer = issue(self.ca, hours=36)
        result = self.publish(chain, key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), newer)
        self.assertEqual(list((self.certs / "generations").glob(".tmp.*")), [])
        self.assertFalse((self.certs / ".current.new").exists(follow_symlinks=False))
        # Killed right after the switch: the new pair is live and consistent.
        chain, key, last = issue(self.ca, hours=40)
        result = self.publish(chain, key, NEST_GRPC_PUBLISH_FAULT="after-switch")
        self.assertEqual(result.returncode, -signal.SIGKILL)
        self.assertEqual(assert_consistent(self, self.certs), last)
        self.assertEqual(self.publish(chain, key).returncode, 0)

    def test_first_publication_killed_between_the_links_serves_one_pair(self):
        chain, key, serial = issue(self.ca)
        result = self.publish(chain, key, NEST_GRPC_PUBLISH_FAULT="after-link-privkey.pem")
        self.assertEqual(result.returncode, -signal.SIGKILL)
        # Only the key name exists, and it points at the generation's key.
        self.assertFalse((self.certs / "fullchain.pem").exists(follow_symlinks=False))
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), serial)

    def test_concurrent_publications_are_serialized(self):
        self.published(hours=12)
        pairs = [issue(self.ca, hours=20 + i) for i in range(6)]
        candidates = [self.candidate(chain, key) for chain, key, _ in pairs]
        processes = [
            subprocess.Popen(
                ["/bin/sh", str(PUBLISH), "--publish", str(c)],
                env=publisher_env(self.certs),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for c in candidates
        ]
        results = []
        for process in processes:
            _, stderr = process.communicate(timeout=120)
            results.append((process.returncode, stderr))
        for code, stderr in results:
            self.assertIn(code, (0, 1), stderr)
            if code == 1:
                self.assertIn("expires before the active certificate", stderr)
        # Whatever the order, the latest-expiring pair ends up active, matched.
        self.assertEqual(assert_consistent(self, self.certs), pairs[-1][2])
        self.assertLessEqual(len(self.generations()), 3)
        self.assertEqual(list((self.certs / "generations").glob(".tmp.*")), [])

    def test_a_volume_written_by_the_earlier_script_is_adopted_unchanged(self):
        chain, key, serial = issue(self.ca)
        write_pair(self.certs, chain, key)
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("adopted the existing pair", result.stderr)
        self.assertTrue((self.certs / "fullchain.pem").is_symlink())
        self.assertEqual((self.certs / "fullchain.pem").read_bytes(), chain)
        self.assertEqual((self.certs / "privkey.pem").read_bytes(), key)
        self.assertEqual(assert_consistent(self, self.certs), serial)
        # Repeated runs (a restart) change nothing.
        current = os.readlink(self.certs / "current")
        self.assertEqual(run_publisher(self.certs, "--once").returncode, 0)
        self.assertEqual(os.readlink(self.certs / "current"), current)

        # Rolling the scripts back: the earlier install_pair renames regular files
        # over the names (replacing the symlinks); the gateway keeps reading them.
        old_chain, old_key, old_serial = issue(self.ca, hours=30)
        for name, data in (("privkey.pem", old_key), ("fullchain.pem", old_chain)):
            (self.certs / f".{name}.new").write_bytes(data)
            os.replace(self.certs / f".{name}.new", self.certs / name)
        self.assertFalse((self.certs / "fullchain.pem").is_symlink())
        self.assertEqual(assert_consistent(self, self.certs), old_serial)
        # ...and forward again: adopted as they are, with nothing deleted.
        self.assertEqual(run_publisher(self.certs, "--once").returncode, 0)
        self.assertEqual(assert_consistent(self, self.certs), old_serial)
        self.assertTrue((self.certs / "privkey.pem").is_symlink())

    def test_a_corrected_chain_for_the_active_leaf_is_published(self):
        """Review finding: same leaf and key, different chain, is a new publication."""
        root = Intermediate()
        full_chain, key, serial = issue(Intermediate(root))
        leaf_only = first_pem(full_chain)
        write_pair(self.certs, leaf_only, key)  # an adopted legacy pair, chain missing
        result = run_publisher(self.certs, "--once")
        self.assertIn("adopted the existing pair", result.stderr)
        result = self.publish(full_chain, key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("published generation", result.stderr)
        self.assertEqual((self.certs / "fullchain.pem").read_bytes(), full_chain)
        self.assertEqual(assert_consistent(self, self.certs), serial)
        self.assertEqual(len(self.generations()), 2)
        # The same bytes again are a no-op.
        self.assertIn("already active", self.publish(full_chain, key).stderr)

    def test_a_mismatched_legacy_pair_is_left_until_a_valid_one_replaces_it(self):
        chain, _, _ = issue(self.ca)
        _, other_key, _ = issue(self.ca)
        write_pair(self.certs, chain, other_key)
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("left the existing live pair as it is", result.stderr)
        self.assertEqual((self.certs / "privkey.pem").read_bytes(), other_key)
        serial = self.published()
        self.assertEqual(assert_consistent(self, self.certs), serial)

    def test_rollback_reactivates_the_previous_generation(self):
        first = self.published(hours=24)
        second = self.published(hours=30)
        result = run_publisher(self.certs, "--rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), first)
        result = run_publisher(self.certs, "--rollback", "../../etc")
        self.assertEqual(result.returncode, 2)
        newest = self.generations()[-1]
        result = run_publisher(self.certs, "--rollback", newest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), second)

    def test_old_generations_are_pruned_but_never_the_active_one(self):
        # Published within the same second or two: name order must still be
        # publication order, so the newest three are the ones kept.
        serials = [self.published(hours=hours) for hours in range(20, 26)]
        self.assertEqual(len(self.generations()), 3)
        kept = [
            x509.load_pem_x509_certificate(
                (self.certs / "generations" / name / "fullchain.pem").read_bytes()
            ).serial_number
            for name in self.generations()
        ]
        self.assertEqual(kept, serials[-3:])
        self.assertIn(
            os.readlink(self.certs / "current").removeprefix("generations/"), self.generations()
        )

    def inbox_candidate(self, name: str, chain: bytes, key: bytes) -> Path:
        return write_pair(self.certs / "inbox" / name, chain, key)

    def test_a_candidate_refused_by_configuration_is_published_once_fixed(self):
        """Review finding: a refusal must not lose the renewal, which the ACME client
        hands off only once."""
        active = self.published(hours=12)
        chain, key, renewed = issue(self.ca, hours=24)
        self.inbox_candidate("20261201T000000Z-renewal", chain, key)
        wrong = self.work / "unrelated-roots.pem"
        wrong.write_bytes(CertificateAuthority("Unrelated CA").pem)
        for _ in range(2):  # every pass retries and keeps it
            result = run_publisher(self.certs, "--once", NEST_GRPC_CERT_TRUST=str(wrong))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("does not verify to", result.stderr)
            self.assertIn("kept candidate 20261201T000000Z-renewal", result.stderr)
            self.assertEqual(live_serial(self.certs), active)
            self.assertEqual(os.listdir(self.certs / "inbox"), ["20261201T000000Z-renewal"])
        # The configuration is fixed: published with no new hand-off.
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), renewed)
        self.assertEqual(os.listdir(self.certs / "inbox"), [])

    def test_settled_candidates_are_removed_and_others_kept(self):
        active = self.published(hours=24)
        old_chain, old_key, _ = issue(self.ca, hours=12)
        bad_chain, _, _ = issue(self.ca, hours=30)
        _, other_key, _ = issue(self.ca, hours=30)
        self.inbox_candidate("1-older-than-active", old_chain, old_key)
        self.inbox_candidate("2-mismatched", bad_chain, other_key)
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Superseded: removed. Invalid here: kept for retry.
        self.assertEqual(os.listdir(self.certs / "inbox"), ["2-mismatched"])
        self.assertEqual(live_serial(self.certs), active)
        # A later valid hand-off is published and settles everything before it.
        chain, key, newer = issue(self.ca, hours=36)
        self.inbox_candidate("3-renewal", chain, key)
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), newer)
        self.assertEqual(os.listdir(self.certs / "inbox"), [])

    def test_a_hand_off_in_progress_is_left_alone(self):
        """The ACME client's staging directory (`.tmp.*`) is never the publisher's."""
        self.published()
        staging = self.certs / "inbox" / ".tmp.abc123"
        staging.mkdir()
        (staging / "fullchain.pem").write_bytes(b"partial")
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((staging / "fullchain.pem").exists())

    def acme(self):
        """A fake lego and `renew-certificate.sh --once` around it: `issues(chain,
        key)` makes lego hold that pair; `issues(None)` makes it a renewal that is not
        due (exit 0, nothing new)."""
        state = self.work / "acme-state"
        (state / "certificates").mkdir(parents=True, exist_ok=True)
        token = self.work / "acme-token"
        token.write_text("synthetic-token")
        fake = self.work / "acme-lego"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)

        def issues(chain: bytes | None, key: bytes | None = None):
            if chain is None or key is None:
                fake.write_text("#!/bin/sh\nexit 0\n")
                return
            (self.work / "acme-issued.crt").write_bytes(chain)
            (self.work / "acme-issued.key").write_bytes(key)
            # renew-certificate.sh names lego's files after its (dotted) host.
            target = state / "certificates" / "localhost.test"
            fake.write_text(
                "#!/bin/sh\n"
                f'cp "{self.work}/acme-issued.crt" "{target}.crt"\n'
                f'cp "{self.work}/acme-issued.key" "{target}.key"\n'
            )

        def renew() -> subprocess.CompletedProcess:
            return subprocess.run(
                ["/bin/sh", str(RENEW), "--once"],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "NEST_GRPC_PUBLIC_HOST": "localhost.test",
                    "NEST_GRPC_ACME_EMAIL": "ops@example.invalid",
                    "NEST_GRPC_ACME_ACCEPT_TOS": "true",
                    "NEST_GRPC_CERT_DIR": str(self.certs),
                    "NEST_GRPC_ACME_STATE": str(state),
                    "NEST_GRPC_CLOUDFLARE_TOKEN_FILE": str(token),
                    "NEST_LEGO_BINARY": str(fake),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )

        return issues, renew

    def renew_and_publish(self, renew) -> str:
        handed = renew()
        self.assertEqual(handed.returncode, 0, handed.stderr)
        published = run_publisher(self.certs, "--once")
        self.assertEqual(published.returncode, 0, published.stderr)
        return handed.stderr + published.stderr

    def test_a_rollback_survives_the_next_renewal_check(self):
        """Review finding: lego still holds the pair rolled away from; the next check
        must not hand it off and publish it again."""
        issues, renew = self.acme()
        first_chain, first_key, first = issue(self.ca, hours=24)
        issues(first_chain, first_key)
        self.renew_and_publish(renew)
        second_chain, second_key, second = issue(self.ca, hours=48)
        issues(second_chain, second_key)
        self.renew_and_publish(renew)
        self.assertEqual(live_serial(self.certs), second)

        result = run_publisher(self.certs, "--rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("held generation", result.stderr)
        self.assertEqual(live_serial(self.certs), first)
        status = run_publisher(self.certs, "--status").stdout
        self.assertIn("rolled back to", status)
        self.assertNotIn("PRIVATE KEY", status)

        # Checks with lego not due, and a restart's immediate check: still rolled back.
        issues(None)
        for _ in range(2):
            log = self.renew_and_publish(renew)
            self.assertIn("held by an operator", log)
            self.assertEqual(assert_consistent(self, self.certs), first)
        # Even a candidate of those bytes already in the inbox is dropped.
        self.inbox_candidate("20261201T000000Z-stale", second_chain, second_key)
        result = run_publisher(self.certs, "--once")
        self.assertIn("an operator moved away from this pair", result.stderr)
        self.assertEqual(live_serial(self.certs), first)
        self.assertEqual(os.listdir(self.certs / "inbox"), [])

        # A genuinely new issuance is still published, and releases the hold.
        third_chain, third_key, third = issue(self.ca, hours=72)
        issues(third_chain, third_key)
        log = self.renew_and_publish(renew)
        self.assertIn("released the hold", log)
        self.assertEqual(assert_consistent(self, self.certs), third)
        self.assertEqual(os.listdir(self.certs / "held"), [])

    def test_an_operator_publish_holds_the_pair_it_replaced(self):
        issues, renew = self.acme()
        lego_chain, lego_key, _ = issue(self.ca, hours=48)
        issues(lego_chain, lego_key)
        self.renew_and_publish(renew)
        # The operator replaces it with an earlier-expiring pair of their own.
        own_chain, own_key, own = issue(self.ca, hours=24)
        result = self.publish(own_chain, own_key, "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        issues(None)
        self.assertIn("held by an operator", self.renew_and_publish(renew))
        self.assertEqual(assert_consistent(self, self.certs), own)
        # Publishing the held pair deliberately releases its hold.
        result = self.publish(lego_chain, lego_key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("released the hold", result.stderr)
        self.assertEqual(live_serial(self.certs), issue_serial(lego_chain))

    def test_the_acme_client_hands_off_only_new_pairs(self):
        state = self.work / "lego"
        issued = state / "certificates"
        issued.mkdir(parents=True)
        token = self.work / "token"
        token.write_text("synthetic-token")
        pair = {"chain": issue(self.ca, hours=24)}
        fake = self.work / "fake-lego"
        fake.write_text(
            "#!/bin/sh\n"
            f'cp "{self.work}/issued.crt" "{issued}/localhost.crt"\n'
            f'cp "{self.work}/issued.key" "{issued}/localhost.key"\n'
        )
        fake.chmod(0o755)

        def lego_issues(chain, key):
            (self.work / "issued.crt").write_bytes(chain)
            (self.work / "issued.key").write_bytes(key)

        def renew():
            return subprocess.run(
                ["/bin/sh", str(RENEW), "--once"],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "NEST_GRPC_PUBLIC_HOST": "localhost.test",
                    "NEST_GRPC_ACME_EMAIL": "ops@example.invalid",
                    "NEST_GRPC_ACME_ACCEPT_TOS": "true",
                    "NEST_GRPC_CERT_DIR": str(self.certs),
                    "NEST_GRPC_ACME_STATE": str(state),
                    "NEST_GRPC_CLOUDFLARE_TOKEN_FILE": str(token),
                    "NEST_LEGO_BINARY": str(fake),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )

        # lego's files are named after NEST_GRPC_PUBLIC_HOST.
        fake.write_text(fake.read_text().replace("localhost.", "localhost.test."))
        chain, key, serial = pair["chain"]
        lego_issues(chain, key)
        result = renew()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("handed the certificate", result.stderr)
        self.assertFalse((self.certs / "fullchain.pem").exists())  # never the live pair
        inbox = sorted(p for p in (self.certs / "inbox").iterdir())
        self.assertEqual(len(inbox), 1)
        self.assertEqual((self.certs / "inbox").stat().st_mode & 0o777, 0o700)
        self.assertNotIn("synthetic-token", result.stderr)
        # Still pending on the next check: no second candidate.
        result = renew()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already waiting for the publisher", result.stderr)
        self.assertEqual(len(list((self.certs / "inbox").iterdir())), 1)
        # The publisher takes it and empties the inbox; then it is live, and the
        # next check hands nothing off.
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), serial)
        self.assertEqual(list((self.certs / "inbox").iterdir()), [])
        snapshot = self.work / "snapshot"
        shutil.copytree(self.certs, snapshot, symlinks=True)
        result = renew()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already live", result.stderr)
        self.assertEqual(list((self.certs / "inbox").iterdir()), [])

        # Review finding: the decision rests on the certificate volume, not on
        # state kept with lego. A lost volume gets the pair back on the next check,
        # with no new issuance (lego still holds the same pair).
        shutil.rmtree(self.certs)
        result = renew()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("handed the certificate", result.stderr)
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), serial)

        # A renewal, then the volume restored from the older snapshot: the renewed
        # pair is handed off again and published, again without issuance.
        chain, key, renewed = issue(self.ca, hours=48)
        lego_issues(chain, key)
        self.assertIn("handed the certificate", renew().stderr)
        self.assertEqual(run_publisher(self.certs, "--once").returncode, 0)
        self.assertEqual(live_serial(self.certs), renewed)
        shutil.rmtree(self.certs)
        shutil.copytree(snapshot, self.certs, symlinks=True)
        self.assertEqual(live_serial(self.certs), serial)  # the stale pair is back
        fake.write_text("#!/bin/sh\nexit 0\n")  # `renew --days 30`: not due, no issuance
        result = renew()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("handed the certificate", result.stderr)
        result = run_publisher(self.certs, "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(assert_consistent(self, self.certs), renewed)
        self.assertEqual(list((self.certs / "inbox").iterdir()), [])
        serial = renewed
        # A failed issuance hands nothing off and leaves the active pair.
        fake.write_text("#!/bin/sh\nexit 1\n")
        result = renew()
        self.assertEqual(result.returncode, 1)
        self.assertIn("the active pair keeps serving", result.stderr)
        self.assertEqual(list((self.certs / "inbox").iterdir()), [])
        self.assertEqual(live_serial(self.certs), serial)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _edge_bind_address() -> str:
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.2", 0))
        return "127.0.0.2"
    except OSError:
        return "127.0.0.1"


def _proxy_v2_header(source_port: int) -> bytes:
    addresses = (
        socket.inet_aton("203.0.113.9")
        + socket.inet_aton("127.0.0.1")
        + struct.pack("!HH", source_port, 443)
    )
    return (
        b"\r\n\r\n\x00\r\nQUIT\n"
        + bytes([0x21, 0x11])
        + struct.pack("!H", len(addresses))
        + addresses
    )


class EdgeProxy:
    """Traefik's TLS passthrough with PROXY protocol v2, as in test_public_gateway."""

    def __init__(self, upstream_port: int, bind_address: str):
        self.upstream_port = upstream_port
        self.bind_address = bind_address
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                downstream, address = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._relay, args=(downstream, address), daemon=True).start()

    def _relay(self, downstream: socket.socket, address):
        try:
            upstream = socket.create_connection(
                ("127.0.0.1", self.upstream_port), source_address=(self.bind_address, 0)
            )
        except OSError:
            downstream.close()
            return
        upstream.sendall(_proxy_v2_header(address[1]))

        def pump(source: socket.socket, sink: socket.socket):
            try:
                while data := source.recv(65536):
                    sink.sendall(data)
            except OSError:
                pass
            finally:
                for sock in (source, sink):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threading.Thread(target=pump, args=(downstream, upstream), daemon=True).start()
        pump(upstream, downstream)

    def close(self):
        self.closed = True
        self.listener.close()


H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + b"\x00\x00\x00\x04\x00\x00\x00\x00\x00"


class Clients:
    """
    Verified TLS clients connecting continuously through the edge: each connection
    checks the chain against the test CA and the name, negotiates h2 and reads the
    server's HTTP/2 SETTINGS frame, then records the serial it was served. Together
    they open about 12 connections a second, under the gateway's new-connection
    limit (20 a second), so every failure is attributable to the certificate.
    """

    def __init__(self, port: int, ca_pem: bytes, threads: int = 4):
        self.port = port
        self.context = ssl.create_default_context(cadata=ca_pem.decode())
        self.context.set_alpn_protocols(["h2"])
        self.lock = threading.Lock()
        self.serials: list[int] = []
        self.failures: list[str] = []
        self.stopping = threading.Event()
        self.pause = threads / 12
        self.threads = [threading.Thread(target=self._run, daemon=True) for _ in range(threads)]
        for thread in self.threads:
            thread.start()

    def handshake(self) -> int:
        with (
            socket.create_connection(("127.0.0.1", self.port), timeout=10) as raw,
            self.context.wrap_socket(raw, server_hostname="localhost") as tls,
        ):
            if tls.selected_alpn_protocol() != "h2":
                raise AssertionError(f"ALPN {tls.selected_alpn_protocol()!r}")
            tls.sendall(H2_PREFACE)
            header = b""
            while len(header) < 9:
                chunk = tls.recv(9 - len(header))
                if not chunk:
                    raise AssertionError("no HTTP/2 frame from the gateway")
                header += chunk
            if header[3] != 0x4:
                raise AssertionError(f"first HTTP/2 frame type {header[3]}, not SETTINGS")
            der = tls.getpeercert(binary_form=True)
            assert der is not None
            return x509.load_der_x509_certificate(der).serial_number

    def _run(self):
        while not self.stopping.is_set():
            try:
                serial = self.handshake()
            except Exception as error:  # noqa: BLE001 - every failure is evidence
                with self.lock:
                    self.failures.append(repr(error))
            else:
                with self.lock:
                    self.serials.append(serial)
            self.stopping.wait(self.pause)

    def wait_for(self, serial: int, timeout: float = 15) -> bool:
        """True once a connection made after this call was served `serial`."""
        deadline = time.monotonic() + timeout
        with self.lock:
            start = len(self.serials)
        while time.monotonic() < deadline:
            with self.lock:
                if serial in self.serials[start:]:
                    return True
            time.sleep(0.05)
        return False

    def recent(self, seconds: float) -> set[int]:
        with self.lock:
            start = len(self.serials)
        time.sleep(seconds)
        with self.lock:
            return set(self.serials[start:])

    def stop(self):
        self.stopping.set()
        for thread in self.threads:
            thread.join(30)


@unittest.skipUnless(TOOLS, "requires deploy/public-grpc, openssl, flock and sha256sum")
@unittest.skipUnless(
    ENVOY or ENVOY_REQUIRED, "set NEST_TEST_ENVOY to an Envoy binary to run the gateway tests"
)
class EnvoyPublicationTests(unittest.TestCase):
    """The real gateway configuration reloading published pairs (CI evidence for R3)."""

    def setUp(self):
        if not ENVOY:
            self.fail("NEST_TEST_ENVOY_REQUIRED=1 but no Envoy binary was found")
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.certs = self.work / "certs"
        self.ca = CertificateAuthority()
        self.n = 0
        self.edge_address = _edge_bind_address()
        self.listen, self.admin = _free_port(), _free_port()
        result = subprocess.run(
            ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh"), "--render", str(self.work / "run")],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "NEST_GRPC_PUBLIC_HOST": "localhost",
                "NEST_GRPC_EDGE_PROXY": f"{self.edge_address}/32",
                # TLS and HTTP/2 end at Envoy; no request reaches an upstream here.
                "NEST_GRPC_UPSTREAM": f"127.0.0.1:{_free_port()}",
                "NEST_GRPC_LISTEN_PORT": str(self.listen),
                "NEST_GRPC_ADMIN_PORT": str(self.admin),
                "NEST_GRPC_CERT_DIR": str(self.certs),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log = self.work / "envoy.log"
        self.envoy: subprocess.Popen | None = None
        self.edge = EdgeProxy(self.listen, self.edge_address)
        self.addCleanup(self.edge.close)

    def start_envoy(self):
        handle = open(self.log, "a")  # noqa: SIM115 - closed in cleanup
        self.addCleanup(handle.close)
        envoy = subprocess.Popen(
            [
                str(ENVOY),
                "-c",
                str(self.work / "run" / "envoy.yaml"),
                "--use-dynamic-base-id",
                "--log-level",
                "info",
            ],
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        self.envoy = envoy
        self.addCleanup(self.stop_envoy, envoy)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if envoy.poll() is not None:
                self.fail(f"Envoy exited: {self.log.read_text()[-4000:]}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.admin}/ready", timeout=2) as r:
                    if r.read().strip() == b"LIVE":
                        return
            except OSError:
                pass
            time.sleep(0.2)
        self.fail(f"Envoy did not become ready: {self.log.read_text()[-4000:]}")

    @staticmethod
    def stop_envoy(envoy: subprocess.Popen):
        if envoy.poll() is None:
            envoy.terminate()
            envoy.wait(30)

    def envoy_serials(self) -> set[int]:
        """The serials Envoy reports loaded (admin /certs)."""
        with urllib.request.urlopen(f"http://127.0.0.1:{self.admin}/certs", timeout=5) as answer:
            data = json.load(answer)
        return {
            int(chain["serial_number"], 16)
            for entry in data.get("certificates", [])
            for chain in entry.get("cert_chain", [])
        }

    def publish(self, chain: bytes, key: bytes, **env) -> subprocess.CompletedProcess:
        self.n += 1
        candidate = write_pair(self.work / f"candidate-{self.n}", chain, key)
        return run_publisher(self.certs, "--publish", str(candidate), **env)

    def rate_limited(self) -> int:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.admin}/stats?filter=rate_limited", timeout=5
        ) as r:
            lines = [line for line in r.read().decode().splitlines() if ":" in line]
        # The connection limiter's counter must be among them, or this proves nothing.
        self.assertTrue(
            any(line.startswith("local_rate_limit.new_connections.") for line in lines), lines
        )
        return sum(int(line.rsplit(":", 1)[1]) for line in lines)

    def assert_no_mismatch_logged(self):
        log = self.log.read_text()
        self.assertNotIn("KEY_VALUES_MISMATCH", log)
        self.assertNotIn("Failed to load", log)

    def test_rotations_reach_concurrent_verified_clients_without_failures(self):
        chain, key, first = issue(self.ca, hours=10)
        self.assertEqual(self.publish(chain, key).returncode, 0)
        self.start_envoy()
        clients = Clients(self.edge.port, self.ca.pem)
        self.addCleanup(clients.stop)
        self.assertTrue(clients.wait_for(first), clients.failures[:3])
        published = {first}
        active = first

        # Repeated valid rotations become the active serial.
        for hours in range(11, 17):
            chain, key, serial = issue(self.ca, hours=hours)
            result = self.publish(chain, key)
            self.assertEqual(result.returncode, 0, result.stderr)
            published.add(serial)
            self.assertTrue(clients.wait_for(serial), f"rotation to {serial:x} never served")
            self.assertEqual(self.envoy_serials(), {serial})
            active = serial

        # Invalid candidates are refused; the previous serial keeps serving.
        good_chain, good_key, _ = issue(self.ca, hours=30)
        _, other_key, _ = issue(self.ca, hours=30)
        for bad_chain, bad_key in (
            (good_chain, other_key),
            (b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", good_key),
            (good_chain, b"not a key\n"),
        ):
            self.assertEqual(self.publish(bad_chain, bad_key).returncode, 1)
            self.assertEqual(clients.recent(0.5), {active})
            self.assertEqual(self.envoy_serials(), {active})

        # Publications killed before the switch leave the previous serial.
        for step in ("validated", "generation-written", "generation-installed", "before-switch"):
            chain, key, _ = issue(self.ca, hours=40)
            result = self.publish(chain, key, NEST_GRPC_PUBLISH_FAULT=step)
            self.assertEqual(result.returncode, -signal.SIGKILL)
            self.assertEqual(clients.recent(0.5), {active})
        # ...and one killed just after it serves the new pair.
        chain, key, serial = issue(self.ca, hours=41)
        result = self.publish(chain, key, NEST_GRPC_PUBLISH_FAULT="after-switch")
        self.assertEqual(result.returncode, -signal.SIGKILL)
        published.add(serial)
        self.assertTrue(clients.wait_for(serial))
        active = serial

        # A gateway restart serves the active pair.
        clients.stop()
        self.assertEqual(clients.failures, [], clients.failures[:3])
        assert self.envoy is not None
        self.stop_envoy(self.envoy)
        self.start_envoy()
        restarted = Clients(self.edge.port, self.ca.pem)
        self.addCleanup(restarted.stop)
        self.assertTrue(restarted.wait_for(active), restarted.failures[:3])
        self.assertEqual(self.envoy_serials(), {active})
        chain, key, serial = issue(self.ca, hours=50)
        self.assertEqual(self.publish(chain, key).returncode, 0)
        published.add(serial)
        self.assertTrue(restarted.wait_for(serial))
        restarted.stop()

        self.assertEqual(restarted.failures, [], restarted.failures[:3])
        self.assertEqual(self.rate_limited(), 0)
        self.assertTrue(set(clients.serials + restarted.serials) <= published)
        self.assertGreater(len(clients.serials), 50)
        self.assert_no_mismatch_logged()

    def test_the_old_two_rename_publication_is_detected(self):
        """Negative control: the harness sees the mismatch the earlier script exposed."""
        chain, key, first = issue(self.ca)
        write_pair(self.certs, chain, key)  # the earlier layout: regular files
        self.start_envoy()
        clients = Clients(self.edge.port, self.ca.pem, threads=2)
        self.addCleanup(clients.stop)
        self.assertTrue(clients.wait_for(first))
        # The earlier install_pair, stopped between its two renames.
        new_chain, new_key, _ = issue(self.ca, hours=30)
        (self.certs / ".privkey.pem.new").write_bytes(new_key)
        os.replace(self.certs / ".privkey.pem.new", self.certs / "privkey.pem")
        deadline = time.monotonic() + 10
        while "KEY_VALUES_MISMATCH" not in self.log.read_text() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIn("KEY_VALUES_MISMATCH", self.log.read_text())
        # Envoy kept the old pair in memory, but a restart now would not start TLS.
        self.assertEqual(clients.recent(0.5), {first})
        clients.stop()
        self.assertEqual(clients.failures, [])

        # The publisher repairs it: the mismatched live pair is not adopted, and
        # the next valid pair is published through `current`.
        result = run_publisher(self.certs, "--once")
        self.assertIn("left the existing live pair as it is", result.stderr)
        fixed = Clients(self.edge.port, self.ca.pem, threads=2)
        self.addCleanup(fixed.stop)
        result = self.publish(new_chain, new_key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(fixed.wait_for(issue_serial(new_chain)))

    def test_a_corrected_chain_reaches_clients(self):
        """Review finding: an adopted leaf-only pair is repaired by publishing its
        full chain; clients that trust only the root then verify."""
        root = Intermediate()
        full_chain, key, serial = issue(Intermediate(root))
        write_pair(self.certs, first_pem(full_chain), key)  # chain missing
        self.start_envoy()
        result = run_publisher(self.certs, "--once")
        self.assertIn("adopted the existing pair", result.stderr)
        probe = Clients(self.edge.port, root.pem, threads=1)
        probe.stop()
        with self.assertRaises(ssl.SSLCertVerificationError):
            probe.handshake()  # the intermediate is missing
        self.assertEqual(self.publish(full_chain, key).returncode, 0)
        deadline = time.monotonic() + 15
        while True:
            try:
                self.assertEqual(probe.handshake(), serial)
                break
            except ssl.SSLCertVerificationError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        self.assert_no_mismatch_logged()

    def test_a_legacy_volume_is_adopted_under_load_without_failures(self):
        chain, key, first = issue(self.ca)
        write_pair(self.certs, chain, key)
        self.start_envoy()
        clients = Clients(self.edge.port, self.ca.pem)
        self.addCleanup(clients.stop)
        self.assertTrue(clients.wait_for(first))
        result = run_publisher(self.certs, "--once")
        self.assertIn("adopted the existing pair", result.stderr)
        self.assertEqual(clients.recent(0.5), {first})
        new_chain, new_key, second = issue(self.ca, hours=30)
        self.assertEqual(self.publish(new_chain, new_key).returncode, 0)
        self.assertTrue(clients.wait_for(second))
        clients.stop()
        self.assertEqual(clients.failures, [], clients.failures[:3])
        self.assertTrue(set(clients.serials) <= {first, second})
        self.assert_no_mismatch_logged()


def issue_serial(chain: bytes) -> int:
    return x509.load_pem_x509_certificate(chain).serial_number


if __name__ == "__main__":
    unittest.main()
