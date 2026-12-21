"""#432: the local-db PostgreSQL's internal CA.

`IssuerTests` run the postgres-tls script (deploy/postgres-tls/nest-postgres-tls.sh)
with the real openssl in temporary directories, as the current user in place of
postgres and with `chown`/`chgrp` stubbed. `EntrypointTests` run the postgres
entrypoint of compose.dokploy.yaml and its reload script with stubs, as
test_postgres_tls_entrypoint.py does. The end-to-end rotation, with a real server and
Controller, is tests/smoke_compose_postgres_internal_ca.sh.
"""

import fcntl
import getpass
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from test_postgres_tls_entrypoint import entrypoint_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "postgres-tls" / "nest-postgres-tls.sh"
USER = getpass.getuser()
TOOLS = all(shutil.which(t) for t in ("openssl", "flock", "date"))


def openssl(*args: str) -> str:
    return subprocess.run(["openssl", *args], check=True, capture_output=True, text=True).stdout


@unittest.skipUnless(SCRIPT.is_file() and TOOLS, "needs the checkout, openssl and flock")
class IssuerTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base)
        for name in ("ca", "tls", "trust", "bin"):
            (self.base / name).mkdir()
        for name in ("chown", "chgrp"):
            stub = self.base / "bin" / name
            stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o755)
        self.env = {
            "PATH": f"{self.base / 'bin'}:{os.environ['PATH']}",
            "NEST_POSTGRES_TLS_CA_DIR": str(self.base / "ca"),
            "NEST_POSTGRES_TLS_DIR": str(self.base / "tls"),
            "NEST_POSTGRES_TLS_TRUST_DIR": str(self.base / "trust"),
            "NEST_POSTGRES_TLS_OWNER": USER,
            "NEST_POSTGRES_TLS_HOSTNAME": "nest-postgres-main",
        }
        self.outputs: list[str] = []

    def run_script(self, *args: str, check: bool = True, **env: str):
        result = subprocess.run(
            ["/bin/sh", str(SCRIPT), *args],
            check=False,
            capture_output=True,
            text=True,
            env={**self.env, **env},
        )
        self.outputs.append(result.stdout + result.stderr)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    @property
    def current(self) -> Path:
        return self.base / "tls" / "current"

    @property
    def trust(self) -> Path:
        return self.base / "trust" / "ca.crt"

    def fingerprint(self) -> str:
        return openssl(
            "x509", "-noout", "-fingerprint", "-sha256", "-in", str(self.current / "server.crt")
        )

    @staticmethod
    def valid_for(crt: str, seconds: int) -> bool:
        result = subprocess.run(
            ["openssl", "x509", "-noout", "-checkend", str(seconds), "-in", crt],
            check=False,
            capture_output=True,
        )
        return result.returncode == 0

    def verifies(self, ca: Path) -> bool:
        result = subprocess.run(
            ["openssl", "verify", "-CAfile", str(ca), str(self.current / "server.crt")],
            check=False,
            capture_output=True,
        )
        return result.returncode == 0

    def tearDown(self):
        # No key material in anything the script printed, whatever the test did.
        keys = [p.read_text() for p in self.base.rglob("*.key")]
        bodies = [line for key in keys for line in key.splitlines() if "-----" not in line]
        for output in self.outputs:
            self.assertNotIn("PRIVATE KEY", output)
            for line in bodies:
                self.assertNotIn(line, output)

    def test_first_start_creates_the_ca_and_a_server_certificate(self):
        self.run_script("ensure")
        crt = str(self.current / "server.crt")
        self.assertTrue(self.verifies(self.trust))
        text = openssl("x509", "-noout", "-text", "-in", crt)
        self.assertIn("DNS:postgres, DNS:nest-postgres-main", text)
        self.assertIn("prime256v1", text)
        self.assertIn("TLS Web Server Authentication", text)
        self.assertIn("CA:FALSE", text)
        ca_text = openssl("x509", "-noout", "-text", "-in", str(self.trust))
        self.assertIn("prime256v1", ca_text)
        self.assertIn("CA:TRUE", ca_text)
        # About 90 days by default (five minutes of skew allowance before).
        self.assertTrue(self.valid_for(crt, 89 * 86400))
        self.assertFalse(self.valid_for(crt, 91 * 86400))
        modes = {
            "ca": 0o700,
            "ca/active/ca.key": 0o600,
            "tls": 0o750,
            "tls/current": 0o750,
            "tls/current/server.key": 0o600,
            "tls/current/server.crt": 0o644,
            "trust": 0o755,
            "trust/ca.crt": 0o644,
        }
        for path, mode in modes.items():
            with self.subTest(path=path):
                self.assertEqual((self.base / path).stat().st_mode & 0o777, mode)
        # The trust directory has only the CA certificate; no key leaves the CA volume.
        self.assertEqual(sorted(p.name for p in (self.base / "trust").iterdir()), ["ca.crt"])
        self.assertTrue(self.run_script("check").returncode == 0)

    def test_a_current_certificate_is_kept(self):
        self.run_script("ensure")
        before = self.fingerprint()
        self.run_script("ensure")
        self.assertEqual(self.fingerprint(), before)
        self.assertEqual(len(list((self.base / "tls").glob("gen-*"))), 1)

    def test_reissued_once_two_thirds_of_the_lifetime_have_passed(self):
        # A 90-second certificate, then a 1-day lifetime: its 90 seconds are less than
        # a third of a day, as a 90-day certificate is in its last 30 days.
        self.run_script("ensure", NEST_POSTGRES_TLS_LEAF_LIFETIME="90s")
        short = self.fingerprint()
        first = os.readlink(self.current)
        self.run_script("ensure", NEST_POSTGRES_TLS_LEAF_LIFETIME="90s")
        self.assertEqual(self.fingerprint(), short)
        result = self.run_script("ensure", NEST_POSTGRES_TLS_LEAF_LIFETIME="1d")
        self.assertIn("two thirds of its lifetime passed", result.stderr)
        self.assertNotEqual(self.fingerprint(), short)
        self.assertTrue(self.verifies(self.trust), "the clients' CA verifies the new one")
        # The replaced generation stays for a server that has not reloaded yet.
        self.assertEqual(
            sorted(p.name for p in (self.base / "tls").glob("gen-*")),
            sorted([first, os.readlink(self.current)]),
        )

    def test_a_new_host_name_or_key_mode_reissues(self):
        self.run_script("ensure")
        before = self.fingerprint()
        result = self.run_script("ensure", NEST_POSTGRES_TLS_HOSTNAME="nest-postgres-release")
        self.assertIn("server names changed", result.stderr)
        text = openssl(
            "x509", "-noout", "-ext", "subjectAltName", "-in", str(self.current / "server.crt")
        )
        self.assertIn("DNS:postgres, DNS:nest-postgres-release", text)
        self.assertNotEqual(self.fingerprint(), before)
        (self.current / "server.key").chmod(0o640)
        self.assertNotEqual(
            self.run_script(
                "check", check=False, NEST_POSTGRES_TLS_HOSTNAME="nest-postgres-release"
            ).returncode,
            0,
        )
        result = self.run_script("ensure", NEST_POSTGRES_TLS_HOSTNAME="nest-postgres-release")
        self.assertIn("key mode or owner changed", result.stderr)
        self.assertEqual((self.current / "server.key").stat().st_mode & 0o777, 0o600)

    def test_ca_rotation_keeps_the_previous_ca_trusted_until_retired(self):
        self.run_script("ensure")
        old_ca = self.base / "old-ca.crt"
        shutil.copy(self.trust, old_ca)
        self.run_script("rotate-ca")
        new_ca = self.base / "ca" / "active" / "ca.crt"
        self.assertTrue(self.verifies(new_ca), "the server certificate is from the new CA")
        self.assertFalse(self.verifies(old_ca))
        bundle = self.trust.read_text()
        self.assertEqual(bundle.count("BEGIN CERTIFICATE"), 2)
        self.assertIn(old_ca.read_text(), bundle)
        self.assertFalse((self.base / "ca" / "previous" / "ca.key").exists(), "old CA key deleted")
        again = self.run_script("rotate-ca", check=False)
        self.assertEqual(again.returncode, 64)
        self.assertIn("run retire-ca first", again.stderr)
        self.run_script("retire-ca")
        self.assertEqual(self.trust.read_text(), new_ca.read_text())
        self.assertEqual(self.run_script("retire-ca", check=False).returncode, 64)
        status = self.run_script("status").stdout
        self.assertIn("previous_ca=no\n", status)

    def test_rotation_trusts_the_new_ca_before_any_leaf_from_it(self):
        self.run_script("ensure")
        # Issuance fails after the new CA exists: the clients must already trust it.
        real = shutil.which("openssl")
        wrapper = self.base / "bin" / "openssl"
        wrapper.write_text(f'#!/bin/sh\n[ "$1" = ca ] && exit 1\nexec {real} "$@"\n')
        wrapper.chmod(0o755)
        result = self.run_script("rotate-ca", check=False)
        self.assertNotEqual(result.returncode, 0)
        wrapper.unlink()
        new_ca = (self.base / "ca" / "active" / "ca.crt").read_text()
        self.assertIn(new_ca, self.trust.read_text())
        self.assertEqual(self.trust.read_text().count("BEGIN CERTIFICATE"), 2)

    def ca(self, name: str) -> str:
        return (self.base / "ca" / name / "ca.crt").read_text()

    def fail_rename(self, suffix: str) -> None:
        """`mv` fails when its destination ends with suffix: an interruption there."""
        real = shutil.which("mv")
        wrapper = self.base / "bin" / "mv"
        wrapper.write_text(
            f"#!/bin/sh\nfor last; do :; done\ncase $last in *{suffix}) exit 1 ;; esac\n"
            f'exec {real} "$@"\n'
        )
        wrapper.chmod(0o755)
        self.addCleanup(wrapper.unlink, missing_ok=True)

    def test_an_interrupted_rotation_keeps_a_usable_ca_and_resumes(self):
        # Each atomic step of rotate-ca, interrupted: the server certificate stays
        # trusted, ensure never makes another CA, and rerunning rotate-ca finishes with
        # the CA it staged (or starts over when nothing was staged).
        for step, staged in (
            ("/ca-*", False),
            ("/next", False),
            ("/previous", True),
            ("/active", True),
        ):
            with self.subTest(step=step):
                for name in ("ca", "tls", "trust"):
                    shutil.rmtree(self.base / name)
                    (self.base / name).mkdir()
                self.run_script("ensure")
                old = self.ca("active")
                self.fail_rename(step)
                self.assertNotEqual(self.run_script("rotate-ca", check=False).returncode, 0)
                (self.base / "bin" / "mv").unlink()
                self.assertEqual(self.ca("active"), old)
                self.assertEqual(self.run_script("check").returncode, 0)
                self.assertTrue(self.verifies(self.trust))
                next_link = self.base / "ca" / "next"
                self.assertEqual(next_link.exists(), staged)
                new = self.ca("next") if staged else None
                if staged:
                    self.assertIn(new, self.trust.read_text(), "staged CA trusted before use")
                    self.assertEqual(self.trust.read_text().count("BEGIN CERTIFICATE"), 2)
                result = self.run_script("ensure")
                self.assertEqual(self.ca("active"), old, "ensure never replaces the CA")
                self.assertEqual("interrupted rotate-ca" in result.stderr, staged)
                status = self.run_script("status").stdout
                self.assertEqual("rotation=interrupted\n" in status, staged)
                retire = self.run_script("retire-ca", check=False)
                self.assertNotEqual(retire.returncode, 0)
                self.run_script("rotate-ca")
                if staged:
                    self.assertEqual(self.ca("active"), new, "finished with the staged CA")
                self.assertNotEqual(self.ca("active"), old)
                self.assertEqual(self.ca("previous"), old)
                self.assertFalse(next_link.exists())
                self.assertFalse((self.base / "ca" / "previous" / "ca.key").exists())
                self.assertTrue(self.verifies(self.base / "ca" / "active" / "ca.crt"))
                self.assertEqual(self.trust.read_text().count("BEGIN CERTIFICATE"), 2)
                dirs = sorted(p.name for p in (self.base / "ca").glob("ca-*"))
                self.assertEqual(len(dirs), 2, "no stray CA left behind")
                self.run_script("retire-ca")
                self.assertEqual(len(list((self.base / "ca").glob("ca-*"))), 1)
                self.assertEqual(self.trust.read_text(), self.ca("active"))

    def test_cleanup_waits_for_the_lock(self):
        # Another command holds the lock with work in progress: a second command must
        # not remove that work before it gets the lock.
        self.run_script("ensure")
        work = [self.base / "ca" / ".new-ca.held", self.base / "tls" / ".current.held"]
        work[0].mkdir()
        work[1].symlink_to("gen-held")
        with (self.base / "ca" / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            waiter = subprocess.Popen(
                ["/bin/sh", str(SCRIPT), "rotate-ca"],
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 10
            while "->" not in Path("/proc/locks").read_text():  # blocked on our lock
                self.assertIsNone(waiter.poll(), "rotate-ca did not wait for the lock")
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            self.assertTrue(all(p.exists() or p.is_symlink() for p in work))
        out, err = waiter.communicate(timeout=30)
        self.outputs.append(out + err)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertFalse(any(p.exists() or p.is_symlink() for p in work))

    def test_a_leaf_never_outlives_the_ca(self):
        self.run_script("ensure")
        active = self.base / "ca" / "active"
        openssl(
            "req", "-x509", "-new", "-key", str(active / "ca.key"), "-days", "2",
            "-subj", "/CN=expiring", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-out", str(active / "ca.crt"),
        )  # fmt: skip
        result = self.run_script("ensure", NEST_POSTGRES_TLS_LEAF_LIFETIME="30d")
        self.assertIn("the CA expires before a full certificate lifetime", result.stderr)
        crt = str(self.current / "server.crt")
        self.assertFalse(self.valid_for(crt, 3 * 86400))
        status = dict(line.split("=", 1) for line in self.run_script("status").stdout.splitlines())
        self.assertLess(int(status["ca_seconds_left"]), 2 * 86400 + 60)

    def test_an_operator_certificate_removes_the_clients_ca(self):
        self.run_script("ensure")
        self.run_script("ensure", NEST_POSTGRES_TLS_OVERRIDE="true")
        self.assertFalse(self.trust.exists())
        self.assertEqual(self.run_script("check", NEST_POSTGRES_TLS_OVERRIDE="true").returncode, 0)
        self.assertIn(
            "mode=override\n", self.run_script("status", NEST_POSTGRES_TLS_OVERRIDE="true").stdout
        )
        self.run_script("ensure")
        self.assertTrue(self.verifies(self.trust), "removing the override restores it")

    def test_status_reports_modes_lifetime_and_names(self):
        self.run_script("ensure")
        status = dict(line.split("=", 1) for line in self.run_script("status").stdout.splitlines())
        self.assertEqual(status["mode"], "internal")
        self.assertEqual(status["leaf_san"], "postgres,nest-postgres-main")
        self.assertEqual(status["names"], "postgres,nest-postgres-main")
        self.assertEqual(status["leaf_key"], f"600:{USER}")
        self.assertEqual(status["ca_key"], f"600:{USER}")
        self.assertEqual(status["tls_dir"].split(":")[0], "750")
        self.assertEqual(status["trust"], f"644:{USER}")
        self.assertEqual(status["leaf_verifies"], "yes")
        self.assertEqual(status["leaf_lifetime"], str(90 * 86400))
        self.assertGreater(int(status["leaf_seconds_left"]), 89 * 86400)
        self.assertEqual(status["trust_cas"], "1")

    def test_invalid_settings_stop_the_service(self):
        for env, message in (
            ({"NEST_POSTGRES_TLS_LEAF_LIFETIME": "soon"}, "must be a duration"),
            ({"NEST_POSTGRES_TLS_LEAF_LIFETIME": "30s"}, "between 60s and 397d"),
            ({"NEST_POSTGRES_TLS_LEAF_LIFETIME": "400d"}, "between 60s and 397d"),
            ({"NEST_POSTGRES_TLS_HOSTNAME": "Nest_DB"}, "one lowercase DNS label"),
        ):
            with self.subTest(env=env):
                result = self.run_script("ensure", check=False, **env)
                self.assertEqual(result.returncode, 64)
                self.assertIn(message, result.stderr)
        self.assertFalse(self.current.exists())

    def test_the_image_runs_the_script(self):
        dockerfile = (SCRIPT.parent / "Dockerfile").read_text()
        self.assertIn("COPY nest-postgres-tls.sh /usr/local/bin/nest-postgres-tls", dockerfile)
        self.assertIn('ENTRYPOINT ["nest-postgres-tls"]', dockerfile)


CERT = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
_LABEL = "PRIVATE " + "KEY"
KEY = f"-----BEGIN {_LABEL}-----\nMIIB\n-----END {_LABEL}-----\n"


@unittest.skipUnless((ROOT / "compose.dokploy.yaml").is_file(), "needs the repository checkout")
class EntrypointTests(unittest.TestCase):
    """The postgres entrypoint without NEST_POSTGRES_TLS_CERT/_KEY: the internal CA."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base)
        self.source, self.tls, self.internal, self.bin = (
            self.base / n for n in ("source", "tls", "internal", "bin")
        )
        for d in (self.source, self.tls, self.internal, self.bin):
            d.mkdir()
        for name in ("server.crt", "server.key"):
            (self.source / name).write_text("none")
        self.kills = self.base / "kills"
        for name, body in (
            ("chown", "exit 0"),
            ("docker-entrypoint.sh", 'echo "STARTED $*"'),
            ("kill", f'echo "$*" >> {self.kills}'),
        ):
            stub = self.bin / name
            stub.write_text(f"#!/bin/sh\n{body}\n")
            stub.chmod(0o755)
        self.env = {"PATH": f"{self.bin}:{os.environ['PATH']}"}

    def generation(self, name: str, key_mode: int = 0o600) -> None:
        gen = self.internal / name
        gen.mkdir()
        (gen / "server.crt").write_text(CERT)
        (gen / "server.key").write_text(KEY)
        (gen / "server.key").chmod(key_mode)
        link = self.internal / "current.new"
        link.symlink_to(name)
        link.replace(self.internal / "current")

    def localize(self, script: str) -> str:
        return (
            script.replace("/run/nest-postgres-tls-source", str(self.source))
            .replace("/run/nest-postgres-tls", str(self.tls))
            .replace("/var/lib/nest-postgres-tls", str(self.internal))
            .replace("600:postgres", f"600:{USER}")
        )

    def start(self):
        return subprocess.run(
            ["/bin/sh", "-euc", self.localize(entrypoint_script())],
            check=False,
            capture_output=True,
            text=True,
            env=self.env,
        )

    def reload(self):
        # The healthcheck runs it with `sh`; kill is a shell builtin, so a function
        # stands in for it.
        script = self.localize((self.tls / "reload").read_text())
        script = f'kill() {{ echo "$*" >> {self.kills}; }}\n' + script
        return subprocess.run(
            ["/bin/sh", "-c", script], check=False, capture_output=True, text=True, env=self.env
        )

    def test_starts_with_the_current_certificate_without_warnings(self):
        self.generation("gen-1")
        result = self.start()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn(
            "TLS required for TCP connections (certificate from the internal CA, gen-1)",
            result.stdout,
        )
        self.assertIn(f"ssl_cert_file={self.internal}/current/server.crt", result.stdout)
        self.assertIn(f"ssl_key_file={self.internal}/current/server.key", result.stdout)
        self.assertIn(f"hba_file={self.tls}/pg_hba.conf", result.stdout)
        self.assertIn("hostnossl all all all reject", (self.tls / "pg_hba.conf").read_text())
        self.assertEqual((self.tls / "generation").read_text(), "gen-1\n")

    def test_refuses_a_key_readable_by_others_or_no_certificate(self):
        result = self.start()
        self.assertEqual(result.returncode, 64)
        self.assertIn("is postgres-tls running?", result.stderr)
        self.generation("gen-1", key_mode=0o640)
        result = self.start()
        self.assertEqual(result.returncode, 64)
        self.assertIn("not 600:", result.stderr)
        self.assertNotIn("STARTED", result.stdout)

    def test_reload_signals_the_server_once_per_new_certificate(self):
        self.generation("gen-1")
        self.assertEqual(self.start().returncode, 0)
        first = self.reload()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse(self.kills.exists(), "no reload without a new certificate")
        self.generation("gen-2")
        second = self.reload()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("reloaded for TLS certificate gen-2", second.stdout)
        self.assertEqual(self.kills.read_text(), "-HUP 1\n")
        self.assertEqual(self.reload().returncode, 0)
        self.assertEqual(self.kills.read_text(), "-HUP 1\n", "once")

    def test_reload_refuses_a_key_with_the_wrong_mode(self):
        self.generation("gen-1")
        self.assertEqual(self.start().returncode, 0)
        self.generation("gen-2", key_mode=0o644)
        result = self.reload()
        self.assertEqual(result.returncode, 1)
        self.assertIn("not reloading", result.stderr)
        self.assertFalse(self.kills.exists())
        self.assertEqual((self.tls / "generation").read_text(), "gen-1\n")

    def test_an_operator_certificate_still_overrides(self):
        (self.source / "server.crt").write_text(CERT)
        (self.source / "server.key").write_text(KEY)
        (self.source / "server.key").chmod(0o400)
        self.generation("gen-1")
        result = self.start()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("certificate from NEST_POSTGRES_TLS_CERT", result.stdout)
        self.assertIn(f"ssl_cert_file={self.tls}/server.crt", result.stdout)
        self.assertFalse((self.tls / "reload").exists(), "no reload of the operator's pair")


if __name__ == "__main__":
    unittest.main()
