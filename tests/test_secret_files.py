"""Settings that name a file with a secret: what messages and `config show` say about them."""

import importlib.util
import json
import os
import sys
import traceback
import unittest
from pathlib import Path
from unittest import mock

import pytest

from nest import config_file, controller, controller_cli
from nest.config import (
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
from nest.db import Database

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


@pytest.mark.parametrize("canary", CANARIES)
@pytest.mark.parametrize("name", SECRET_FILE_SETTINGS)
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


@pytest.mark.parametrize("name", SECRET_FILE_SETTINGS)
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
    environ = {**BASE, "NEST_SMTP_CA_FILE": "/no/such/ca.pem", "NEST_TLS_CERT_FILE": "ca.pem"}
    text = "\n".join(problems(environ))
    assert "NEST_SMTP_CA_FILE points to '/no/such/ca.pem', which is not a readable file" in text
    assert "NEST_TLS_CERT_FILE must be an absolute path, got 'ca.pem'" in text
    _, out, _ = command(capsys, environ, "show")
    assert "/no/such/ca.pem" in out


def _readers(path: str):
    url = Secret(BASE["NEST_DATABASE_URL"])
    google = GoogleAuthConfig("id", "https://nest.example.org/cb", client_secret_file=path)
    return {
        "NEST_DATABASE_PASSWORD_FILE": lambda: Database(DatabaseConfig(url, password_file=path)),
        "NEST_TLS_KEY_FILE": TLSConfig(cert_pem="cert", key_file=path).credentials,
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
    if name == "NEST_TLS_KEY_FILE":
        assert _readers(str(path))[name]()[0] == b"\xff\n"  # OpenSSL reads the bytes.
        return
    with pytest.raises(OSError, match=f"{name}: the file is not UTF-8 text") as caught:
        _readers(str(path))[name]()
    assert MARK not in "".join(traceback.format_exception(caught.value))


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
        for name in SECRET_FILE_SETTINGS:
            section, _, key = config_file.BY_ENV[name].key.rpartition(".")
            toml = tmp_path / "nest.toml"
            toml.write_text(f"[{section}]\n{key} = '{canary}'\n")
            values = {**BASE, "NEST_CONFIG_FILE": str(toml)}
            checks = doctor.config_check_problems(config_file, values, {})
            text = "\n".join(c.detail for c in checks)
            assert MARK not in text
            if not canary.startswith("/"):
                assert f"{name} (from nest.toml {section}.{key}) must be an absolute path" in text
