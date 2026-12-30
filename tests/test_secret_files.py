"""Settings that name a file with a secret or a certificate: what messages and `config show` say about them."""

import importlib.util
import json
import os
import sys
import traceback
import unittest
from pathlib import Path
from unittest import mock

import pytest
from psycopg.conninfo import conninfo_to_dict

from nest import _logging, config, config_file, controller, controller_cli
from nest.config import (
    HIDDEN_FILE_SETTINGS,
    SECRET_FILE_SETTINGS,
    SECRET_SETTINGS,
    ConfigError,
    DatabaseConfig,
    GoogleAuthConfig,
    Secret,
    SMTPConfig,
    TLSConfig,
    load_controller_config,
)
from nest.db import Database, DatabaseError

pytest.importorskip("boto3")

CANARIES = ("/c2VjcmV0+canary7f3a91/x==", "c2VjcmV0+canary7f3a91/x==")
"""A secret in a setting that takes a path, with and without a leading `/`."""
MARK = "canary7f3a91"
ONE_LINE = tuple(n for n in SECRET_FILE_SETTINGS if "PASSWORD" in n or "SECRET" in n)
PRIVATE = ("NEST_DATABASE_SSLKEY", "NEST_SSH_IDENTITY_FILE")
BASE = {
    "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
    "NEST_PUBLIC_URL": "https://nest.example.org",
    "NEST_EMAIL_ENABLED": "true",
    "NEST_EMAIL_FROM": "nest@example.org",
    "NEST_SMTP_HOST": "smtp.example.org",
    "NEST_SMTP_USERNAME": "nest",
    "NEST_GOOGLE_CLIENT_ID": "id.apps.googleusercontent.com",
    "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.org/auth/google/callback",
    "NEST_ARCHIVE_BACKEND": "s3",
    "NEST_FILES_BACKEND": "s3",
    "NEST_FILES_S3_ENCRYPTION_AT_REST": "true",
}
"""Every reader of a secret's file is in use."""


@pytest.fixture(autouse=True)
def no_default_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config_file, "DEFAULT_CONFIG_FILE", str(tmp_path / "absent.toml"))


def problems(environ):
    with pytest.raises(ConfigError) as caught:
        load_controller_config(environ)
    return caught.value.problems


def command(capsys, environ, *argv):
    with mock.patch.dict(os.environ, environ, clear=True):
        code = controller_cli.main(["config", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def startup(environ):
    with (
        mock.patch.dict(os.environ, environ, clear=True),
        unittest.TestCase().assertLogs("nest", "DEBUG") as logs,
        pytest.raises(SystemExit) as caught,
    ):
        controller.main()
    assert caught.value.code == 2
    return "\n".join(logs.output)


def test_every_secret_with_a_file_form_is_listed():
    # `tls.cert` and the like are refused in the configuration file, but are no secrets.
    files = {
        config_file.BY_KEY[entry.file_key].env
        for entry in config_file.SETTINGS
        if entry.file_key and entry.env in SECRET_SETTINGS
    }
    assert files == set(SECRET_FILE_SETTINGS)
    # A certificate's file can have its key too.
    certificates = {"NEST_TLS_CERT_FILE", "NEST_DATABASE_SSLCERT"}
    assert set(HIDDEN_FILE_SETTINGS) == files | certificates


@pytest.mark.parametrize("canary", CANARIES)
@pytest.mark.parametrize("name", HIDDEN_FILE_SETTINGS)
def test_a_value_that_is_no_file_is_in_no_message(name, canary, capsys):
    environ = {**BASE, name: canary}
    found = [p for p in problems(environ) if p.startswith(name)]
    assert len(found) == 1
    absolute = canary.startswith("/")
    assert ("is not a readable file" if absolute else "must be an absolute path") in found[0]

    code, out, err = command(capsys, environ, "check")
    assert (code, name in err) == (2, True)
    log = startup(environ)
    assert name in log
    _, shown, show_err = command(capsys, environ, "show", "--json")
    [row] = [row for row in json.loads(shown) if row["env"] == name]
    expected = "<set, but no such file>" if absolute else "<set, but not an absolute path>"
    assert row["value"] == expected
    _, table, _ = command(capsys, environ, "show")
    for text in (*found, out, err, log, shown, show_err, table):
        assert MARK not in text


@pytest.mark.parametrize("name", HIDDEN_FILE_SETTINGS)
def test_a_file_that_cannot_be_used_is_reported_without_its_path(name, tmp_path, capsys):
    path = tmp_path / MARK
    cases = [(b"", 0o000, "is not a readable file")] if os.geteuid() else []
    if name in ONE_LINE:
        cases += [
            (b"\xff\xfe secret", 0o600, "cannot be read as UTF-8 text"),
            (b" \n", 0o600, "is empty"),
            (b"one\ntwo\n", 0o600, "must hold the secret on one line"),
        ]
    if name in PRIVATE:
        cases.append((b"key", 0o644, "is readable by other users"))
    for content, mode, expected in cases:
        path.write_bytes(content)
        path.chmod(mode)
        found = [p for p in problems({**BASE, name: str(path)}) if name in p and expected in p]
        assert len(found) == 1, expected
        assert MARK not in found[0]
        # The file exists, so its path is no secret.
        _, out, _ = command(capsys, {**BASE, name: str(path)}, "show")
        assert str(path) in out
        path.chmod(0o600)
        path.unlink()


def test_another_file_is_reported_with_its_path(capsys):
    environ = {
        **BASE,
        "NEST_SMTP_CA_FILE": "/no/such/ca.pem",
        "NEST_DATABASE_SSLROOTCERT": "ca.pem",
    }
    text = "\n".join(problems(environ))
    assert "NEST_SMTP_CA_FILE points to '/no/such/ca.pem', which is not a readable file" in text
    assert "NEST_DATABASE_SSLROOTCERT must be an absolute path, got 'ca.pem'" in text
    _, out, _ = command(capsys, environ, "show")
    assert "/no/such/ca.pem" in out


def _readers(path: str):
    url = Secret(BASE["NEST_DATABASE_URL"])
    google = GoogleAuthConfig("id", "https://nest.example.org/cb", client_secret_file=path)
    return {
        "NEST_DATABASE_PASSWORD_FILE": lambda: Database(DatabaseConfig(url, password_file=path)),
        "NEST_TLS_KEY_FILE": TLSConfig(cert_pem="cert", key_file=path).credentials,
        "NEST_TLS_CERT_FILE": lambda: TLSConfig(cert_file=path, key_pem=Secret("k")).credentials()[
            ::-1
        ],
        "NEST_SMTP_PASSWORD_FILE": SMTPConfig("smtp", 587, password_file=path).read_password,
        "NEST_GOOGLE_CLIENT_SECRET_FILE": google.read_client_secret,
    }


@pytest.mark.parametrize("name", _readers(""))
def test_a_later_read_reports_the_setting(name, tmp_path):
    path = tmp_path / MARK
    with pytest.raises(FileNotFoundError) as caught:
        _readers(str(path))[name]()
    assert name in str(caught.value)
    assert MARK not in "".join(traceback.format_exception(caught.value))
    path.write_bytes(b"\xff\n")
    if name.startswith("NEST_TLS_"):
        assert _readers(str(path))[name]()[0] == b"\xff\n"  # OpenSSL reads the bytes.
        return
    with pytest.raises(OSError, match=f"{name}: the file is not UTF-8 text") as caught:
        _readers(str(path))[name]()
    assert MARK not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("name", PRIVATE)
def test_a_file_removed_during_the_check_is_reported(name, tmp_path):
    path = tmp_path / MARK
    path.write_text("key")
    path.chmod(0o600)
    real = os.stat

    def stat(target, *args, **kwargs):
        # `isfile` finds it, the look at its mode doesn't.
        if target == str(path) and sys._getframe(1).f_code.co_name == "private_file":
            path.unlink(missing_ok=True)
        return real(target, *args, **kwargs)

    with mock.patch.object(config.os, "stat", stat):
        found = [p for p in problems({**BASE, name: str(path)}) if name in p]
    assert found[0] == f"{name} points to a path (not shown), which is not a readable file"
    assert not path.exists() and MARK not in "".join(found)


def _short(environ):
    return [w for w in load_controller_config(environ).warnings if "too short" in w]


def test_a_secret_too_short_to_be_masked_is_a_warning(tmp_path):
    environ = {k: v for k, v in BASE.items() if "S3" not in k and "BACKEND" not in k}
    path = tmp_path / "secret"
    for secret, short in (("q7!x", True), ("q7!xq7!", True), ("q7!xq7!x", False)):
        path.write_text(f" {secret}\n")
        path.chmod(0o600)
        for direct in ("NEST_DATABASE_PASSWORD", "NEST_SMTP_PASSWORD", "NEST_GOOGLE_CLIENT_SECRET"):
            others = {"NEST_SMTP_PASSWORD": "x" * 8, "NEST_GOOGLE_CLIENT_SECRET": "x" * 8}
            others.pop(direct, None)
            for name, value in ((direct, secret), (f"{direct}_FILE", str(path))):
                found = _short({**environ, **others, name: value})
                assert len(found) == short, (name, secret)
                assert all(name in w and secret not in w for w in found)
        good = {"NEST_SMTP_PASSWORD": "x" * 8, "NEST_GOOGLE_CLIENT_SECRET": "x" * 8}
        for url in (
            f"postgresql://nest:{secret}@db/nest",
            f"postgresql://db/nest?password={secret}",
        ):
            found = _short({**environ, **good, "NEST_DATABASE_URL": url})
            assert len(found) == short
            assert all("NEST_DATABASE_URL" in w and secret not in w for w in found)


SIGN_IN = {k: v for k, v in BASE.items() if "S3" not in k and "BACKEND" not in k} | {
    "NEST_SMTP_PASSWORD": "x" * 8,
    "NEST_GOOGLE_CLIENT_SECRET": "x" * 8,
}


@pytest.fixture
def registered(monkeypatch):
    """The secrets the log handler masks, with none from another test."""
    found: set[str] = set()
    monkeypatch.setattr(_logging, "_secrets", found)
    return found


@pytest.mark.parametrize(
    ("url", "used"),
    [
        ("postgresql://nest:%40%2F%23@db/nest", {"password": "@/#"}),
        ("postgresql://nest:%40%2F%23long%20one@db/nest", {"password": "@/#long one"}),
        ("postgresql://nest@db/nest?password=%40%2F%23", {"password": "@/#"}),
        ("postgresql://nest@db/nest?password=q7%21xq7%21x", {"password": "q7!xq7!x"}),
        ("postgresql://nest@db/nest?password=q7!xq7!+", {"password": "q7!xq7!+"}),
        ("postgresql://nest:q7!+q7!+@db/nest", {"password": "q7!+q7!+"}),
        ("postgresql://nest:longenough@db/nest?password=q7!x", {"password": "q7!x"}),
        ("postgresql://nest:q7!x@db/nest?password=longenough", {"password": "longenough"}),
        ("postgresql://nest@db/nest?password=q7!x&password=longenough", {"password": "longenough"}),
        ("postgresql://nest@db/nest?sslpassword=%40%2F%23", {"sslpassword": "@/#"}),
        (
            "postgresql://nest:longenough@db/nest?sslpassword=an%2Bother%20one",
            {"password": "longenough", "sslpassword": "an+other one"},
        ),
        ("postgresql://nest@db/nest", {}),
    ],
)
def test_one_value_for_the_database_password(url, used, registered):
    """It is the one libpq uses, for the warning, the log handler and driver messages."""
    environ = {**SIGN_IN, "NEST_DATABASE_URL": url}
    assert _short(environ) == [
        f"The {key} in NEST_DATABASE_URL is too short to be masked in the logs; use a longer one"
        for key, value in used.items()
        if len(value) < 8
    ]
    database = Database(DatabaseConfig(Secret(url)))
    info = conninfo_to_dict(database.conninfo())
    assert {key: info[key] for key in ("password", "sslpassword") if key in info} == used
    for value in used.values():
        assert (value in registered) == (len(value) >= 8)
        assert value not in database.scrub(f"failed for {value} at the server")
        if len(value) >= 8:
            assert _logging.redact(f"failed for {value}.") == "failed for ***."


def test_a_url_libpq_cannot_read_has_no_password_to_measure(registered):
    url = "postgresql://nest:%zzcanary7f3a91@db/nest"
    assert _short({**SIGN_IN, "NEST_DATABASE_URL": url}) == []
    with pytest.raises(DatabaseError) as caught:
        Database(DatabaseConfig(Secret(url))).connect()
    assert MARK not in str(caught.value)


def test_the_warning_and_the_log_handler_have_one_limit(registered):
    for secret, masked in (("q7!xq7!", False), ("q7!xq7!x", True)):
        registered.clear()
        _logging.register_secret(secret)
        assert _logging.redact(f"a {secret} b") == ("a *** b" if masked else f"a {secret} b")
        assert len(_short({**SIGN_IN, "NEST_DATABASE_PASSWORD": secret})) == (not masked)


def test_the_controller_logs_the_warning_at_startup():
    environ = {**SIGN_IN, "NEST_DATABASE_PASSWORD": "q7!xq7!"}
    with (
        mock.patch.dict(os.environ, environ, clear=True),
        mock.patch.object(controller, "open_database", side_effect=SystemExit(3)),
        unittest.TestCase().assertLogs("nest", "WARNING") as logs,
        pytest.raises(SystemExit) as caught,
    ):
        controller.main()
    assert caught.value.code == 3
    [line] = [line for line in logs.output if "too short" in line]
    assert "NEST_DATABASE_PASSWORD is too short to be masked in the logs" in line
    assert "q7!xq7!" not in "".join(logs.output)


@pytest.mark.parametrize("backend", ["ARCHIVE", "FILES"])
def test_an_s3_key_is_checked_and_used_from_one_read(backend, tmp_path, registered):
    path = tmp_path / "key"
    path.write_text("first-secret-key\n")
    name = f"NEST_{backend}_S3_SECRET_ACCESS_KEY_FILE"
    names = {
        "bucket": f"NEST_{backend}_S3_BUCKET",
        "region": f"NEST_{backend}_S3_REGION",
        "endpoint": f"NEST_{backend}_S3_ENDPOINT",
        "path_style": f"NEST_{backend}_S3_PATH_STYLE",
        "access_key_id": f"NEST_{backend}_S3_ACCESS_KEY_ID",
        "secret_access_key": name.removesuffix("_FILE"),
        "secret_access_key_file": name,
    }
    environ = {
        names["bucket"]: "nest-runs",
        names["region"]: "us-east-1",
        names["access_key_id"]: "id",
        name: str(path),
    }
    reads = []
    real = config._Reader._file_text

    def read(self, *args):
        reads.append(args)
        text = real(self, *args)
        path.write_text("x\ny\n")  # Another file takes its place right after.
        return text

    reader = config._Reader(environ)
    with mock.patch.object(config._Reader, "_file_text", read):
        settings = config._s3(reader, "the store", names)
    assert settings is not None
    assert settings["secret_access_key"].reveal() == "first-secret-key"
    assert (len(reads), registered, reader.problems) == (1, {"first-secret-key"}, [])


def test_an_s3_key_too_short_to_be_masked_is_a_warning():
    environ = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_SLURM_SSH_USER": "op",
        "NEST_CONTROLLER_BIND": "127.0.0.1:50051",
        "NEST_DATABASE_URL": BASE["NEST_DATABASE_URL"],
        "NEST_ARCHIVE_BACKEND": "s3",
        "NEST_ARCHIVE_S3_BUCKET": "nest-runs",
        "NEST_ARCHIVE_S3_REGION": "us-east-1",
        "NEST_ARCHIVE_S3_ACCESS_KEY_ID": "id",
    }
    name = "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY"
    [warning] = _short({**environ, name: "q7!x"})
    assert warning.startswith(name) and "q7!x" not in warning
    assert _short({**environ, name: "q7!xq7!x"}) == []


@pytest.mark.parametrize("canary", CANARIES)
def test_the_deploy_doctor_leaves_the_value_out(canary, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "nest-deploy-doctor.py"
    if not script.is_file():
        pytest.skip("the image has no scripts")
    spec = importlib.util.spec_from_file_location("nest_deploy_doctor_files", script)
    assert spec is not None and spec.loader is not None
    doctor = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {spec.name: doctor}):
        spec.loader.exec_module(doctor)
        for name in HIDDEN_FILE_SETTINGS:
            section, _, key = config_file.BY_ENV[name].key.rpartition(".")
            toml = tmp_path / "nest.toml"
            toml.write_text(f"[{section}]\n{key} = '{canary}'\n")
            values = {**BASE, "NEST_CONFIG_FILE": str(toml)}
            checks = doctor.config_check_problems(config_file, values, {})
            text = "\n".join(c.detail for c in checks)
            assert MARK not in text
            if not canary.startswith("/"):
                assert f"{name} (from nest.toml {section}.{key}) must be an absolute path" in text
