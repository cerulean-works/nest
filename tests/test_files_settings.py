"""The settings of file transfer (#527), parts 1 and 3a: `NEST_FILES_BACKEND`,
`NEST_FILES_LINK_SECONDS`, `NEST_FILES_PROJECT_BYTES`, `NEST_FILES_RETENTION_DAYS` and
`NEST_FILES_S3_*` are read and checked, and a Controller refuses to start with
`NEST_FILES_BACKEND=s3` until file transfer is complete. Nothing is built from them yet, and
nothing here talks to a storage service: the values are names made up for the tests."""

import os
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from nest import config_file
from nest.config import ConfigError, load_controller_config

BUCKET = "nest-files-test"
ARCHIVE_BUCKET = "nest-archive-test"
REFUSAL = "NEST_FILES_BACKEND=s3 is refused until file transfer is complete (PR 9 of #527)"
STATEMENT = "NEST_FILES_BACKEND=s3 needs NEST_FILES_S3_ENCRYPTION_AT_REST=true"


def base() -> dict[str, str]:
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_SLURM_SSH_USER": "op",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_CONTROLLER_BIND": "127.0.0.1:50051",
    }


def store() -> dict[str, str]:
    """Every setting a file store needs, apart from the one that is refused."""
    return {
        **base(),
        "NEST_FILES_BACKEND": "s3",
        "NEST_FILES_S3_ENCRYPTION_AT_REST": "true",
        "NEST_FILES_S3_BUCKET": BUCKET,
        "NEST_FILES_S3_REGION": "us-east-1",
        "NEST_FILES_S3_ENDPOINT": "https://files.example.test",
        "NEST_FILES_S3_PATH_STYLE": "true",
        "NEST_FILES_S3_ACCESS_KEY_ID": "testing",
        "NEST_FILES_S3_SECRET_ACCESS_KEY": "testing-secret-canary",
    }


def archive(**changes: str) -> dict[str, str]:
    """The run archive on S3, on its own bucket and with its own credentials."""
    return {
        "NEST_ARCHIVE_BACKEND": "s3",
        "NEST_ARCHIVE_S3_BUCKET": ARCHIVE_BUCKET,
        "NEST_ARCHIVE_S3_REGION": "us-east-1",
        "NEST_ARCHIVE_S3_ENDPOINT": "https://files.example.test",
        "NEST_ARCHIVE_S3_ACCESS_KEY_ID": "archive-key",
        "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY": "archive-secret-canary",
        **changes,
    }


class FilesSettingsTests(unittest.TestCase):
    def problems(self, settings: dict[str, str]) -> list[str]:
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(settings)
        return list(caught.exception.problems)

    def without(self, *names: str) -> dict[str, str]:
        settings = store()
        for name in names:
            del settings[name]
        return settings

    def test_file_transfer_is_off_by_default(self):
        config = load_controller_config(base())
        self.assertEqual((config.files_backend, config.files_link_seconds), ("none", 900))
        self.assertIn("files_backend", config.summary())
        self.assertIn("files_link_seconds", config.summary())

    def test_s3_is_refused_after_every_setting_held(self):
        self.assertEqual(self.problems(store()), [REFUSAL])

    def test_a_store_setting_without_s3_is_refused(self):
        for name in store():
            if name.startswith("NEST_FILES_S3_"):
                with self.subTest(name=name):
                    settings = {**base(), name: "a-value"}
                    self.assertIn(f"{name} needs NEST_FILES_BACKEND=s3", self.problems(settings))

    def test_the_link_lifetime_is_60_to_900_seconds(self):
        for seconds in ("59", "0", "901", "15m"):
            with self.subTest(seconds=seconds):
                settings = {**base(), "NEST_FILES_LINK_SECONDS": seconds}
                self.assertTrue(
                    any(
                        p.startswith("NEST_FILES_LINK_SECONDS must be")
                        for p in self.problems(settings)
                    )
                )
        self.assertIn(
            "NEST_FILES_LINK_SECONDS must be at most 900, got 901",
            self.problems({**base(), "NEST_FILES_LINK_SECONDS": "901"}),
        )
        for seconds in ("60", "300", "900"):
            config = load_controller_config({**base(), "NEST_FILES_LINK_SECONDS": seconds})
            self.assertEqual(config.files_link_seconds, int(seconds))

    def test_a_project_holds_at_most_500_gb_and_its_files_stay_30_days_by_default(self):
        config = load_controller_config(base())
        self.assertEqual(
            (config.files_project_bytes, config.files_retention_days), (500 * 10**9, 30)
        )
        self.assertIn("files_project_bytes", config.summary())
        self.assertIn("files_retention_days", config.summary())
        config = load_controller_config(
            {**base(), "NEST_FILES_PROJECT_BYTES": "1000000000", "NEST_FILES_RETENTION_DAYS": "7"}
        )
        self.assertEqual((config.files_project_bytes, config.files_retention_days), (10**9, 7))

    def test_the_limit_of_a_project_is_a_whole_number_of_bytes_from_1(self):
        for value in ("0", "-1", "500 GB", "1e12"):
            with self.subTest(value=value):
                self.assertIn(
                    f"NEST_FILES_PROJECT_BYTES must be a whole number of at least 1, got {value!r}",
                    self.problems({**base(), "NEST_FILES_PROJECT_BYTES": value}),
                )

    def test_the_days_of_retention_are_from_1_to_90(self):
        for days in ("0", "91", "month"):
            with self.subTest(days=days):
                self.assertTrue(
                    any(
                        problem.startswith("NEST_FILES_RETENTION_DAYS must be")
                        for problem in self.problems({**base(), "NEST_FILES_RETENTION_DAYS": days})
                    )
                )
        self.assertIn(
            "NEST_FILES_RETENTION_DAYS must be at most 90, got 91",
            self.problems({**base(), "NEST_FILES_RETENTION_DAYS": "91"}),
        )
        for days in ("1", "45", "90"):
            config = load_controller_config({**base(), "NEST_FILES_RETENTION_DAYS": days})
            self.assertEqual(config.files_retention_days, int(days))

    def test_an_unknown_backend_is_refused(self):
        settings = {**base(), "NEST_FILES_BACKEND": "S3"}
        self.assertEqual(
            self.problems(settings),
            ["NEST_FILES_BACKEND must be one of none, s3, got 'S3'"],
        )

    def test_s3_needs_the_operator_s_statement_on_encryption_at_rest(self):
        for value in (None, "false", "no"):
            settings = self.without("NEST_FILES_S3_ENCRYPTION_AT_REST")
            if value is not None:
                settings["NEST_FILES_S3_ENCRYPTION_AT_REST"] = value
            with self.subTest(value=value):
                self.assertTrue(any(p.startswith(STATEMENT) for p in self.problems(settings)))

    def test_s3_needs_a_bucket_a_region_and_credentials(self):
        for name, needed in (
            ("NEST_FILES_S3_BUCKET", "NEST_FILES_BACKEND=s3 needs NEST_FILES_S3_BUCKET"),
            ("NEST_FILES_S3_REGION", "NEST_FILES_BACKEND=s3 needs NEST_FILES_S3_REGION"),
            ("NEST_FILES_S3_ACCESS_KEY_ID", "NEST_FILES_BACKEND=s3 needs"),
            ("NEST_FILES_S3_SECRET_ACCESS_KEY", "NEST_FILES_BACKEND=s3 needs"),
        ):
            with self.subTest(name=name):
                problems = self.problems(self.without(name))
                self.assertEqual(len(problems), 2, problems)
                self.assertIn(needed, problems[0])
                self.assertEqual(problems[1], REFUSAL)

    def test_every_problem_is_reported_at_once_without_the_secret(self):
        settings = {
            **self.without("NEST_FILES_S3_BUCKET", "NEST_FILES_S3_REGION"),
            "NEST_FILES_S3_BUCKET": "Bad_Bucket",
            "NEST_FILES_S3_ENDPOINT": "http://files.example.test",
            "NEST_FILES_LINK_SECONDS": "1",
        }
        problems = self.problems(settings)
        self.assertEqual(len(problems), 5, problems)
        self.assertIn("NEST_FILES_LINK_SECONDS must be a whole number of at least 60", problems[0])
        self.assertIn("NEST_FILES_S3_BUCKET is not a valid bucket name", problems[1])
        self.assertEqual("NEST_FILES_BACKEND=s3 needs NEST_FILES_S3_REGION", problems[2])
        self.assertIn("https://", problems[3])
        self.assertEqual(problems[4], REFUSAL)
        self.assertNotIn("testing-secret-canary", repr(problems))

    def test_the_secret_key_can_come_from_a_private_file(self):
        handle, path = tempfile.mkstemp()
        self.addCleanup(os.unlink, path)
        os.write(handle, b"file-secret-canary\n")
        os.close(handle)
        os.chmod(path, stat.S_IRUSR)
        settings = self.without("NEST_FILES_S3_SECRET_ACCESS_KEY")
        settings["NEST_FILES_S3_SECRET_ACCESS_KEY_FILE"] = path
        self.assertEqual(self.problems(settings), [REFUSAL])

    def test_the_store_must_not_be_the_run_archive_s(self):
        # The same bucket name and the same access key ID.
        same = {**store(), **archive(NEST_ARCHIVE_S3_BUCKET=BUCKET)}
        same["NEST_ARCHIVE_S3_ACCESS_KEY_ID"] = "testing"
        self.assertEqual(
            self.problems(same),
            [
                (
                    "NEST_FILES_S3_BUCKET must differ from NEST_ARCHIVE_S3_BUCKET: the file "
                    "store needs a bucket name of its own, whatever the endpoint"
                ),
                (
                    "NEST_FILES_S3_ACCESS_KEY_ID is the run archive's: user files need credentials "
                    "of their own"
                ),
                REFUSAL,
            ],
        )

    def test_the_same_bucket_name_is_refused_whatever_the_endpoints_are(self):
        # The endpoints are not read by this check (ruling on #546): the same name
        # can be one store written another way.
        same_name = (
            ("https://files.example.test", "https://files.example.test"),
            ("https://files.example.test", "https://archive.example.test"),
            ("https://archive.example.test", "https://files.example.test"),
            (None, None),
            (None, "https://files.example.test"),
            ("https://files.example.test", None),
        )
        for files_endpoint, archive_endpoint in same_name:
            with self.subTest(files_endpoint=files_endpoint, archive_endpoint=archive_endpoint):
                settings = {
                    **store(),
                    **archive(NEST_ARCHIVE_S3_BUCKET=BUCKET),
                    "NEST_ARCHIVE_S3_ACCESS_KEY_ID": "archive-key",
                }
                for name, endpoint in (
                    ("NEST_FILES_S3_ENDPOINT", files_endpoint),
                    ("NEST_ARCHIVE_S3_ENDPOINT", archive_endpoint),
                ):
                    if endpoint is None:
                        del settings[name]
                    else:
                        settings[name] = endpoint
                self.assertEqual(
                    self.problems(settings),
                    [
                        (
                            "NEST_FILES_S3_BUCKET must differ from NEST_ARCHIVE_S3_BUCKET: "
                            "the file store needs a bucket name of its own, whatever the endpoint"
                        ),
                        REFUSAL,
                    ],
                )

    def test_another_bucket_name_or_another_key_makes_no_conflict(self):
        self.assertEqual(self.problems({**store(), **archive()}), [REFUSAL])
        # Another bucket name on the same endpoint passes this check.
        self.assertEqual(
            self.problems(
                {
                    **store(),
                    **archive(
                        NEST_ARCHIVE_S3_BUCKET="another-archive-bucket",
                        NEST_ARCHIVE_S3_ENDPOINT="https://files.example.test",
                    ),
                }
            ),
            [REFUSAL],
        )
        # The access key ID check refuses by itself.
        only_key = {
            **store(),
            **archive(NEST_ARCHIVE_S3_ACCESS_KEY_ID="testing"),
        }
        self.assertEqual(
            self.problems(only_key),
            [
                (
                    "NEST_FILES_S3_ACCESS_KEY_ID is the run archive's: user files need credentials "
                    "of their own"
                ),
                REFUSAL,
            ],
        )

    def test_a_port_the_endpoint_cannot_use_is_refused_for_both_stores(self):
        # The reader of the S3 settings is one for the run archive and the file store
        # (ruling on #546). `urlsplit(...).port` raises on such a port, so the problem
        # is reported and the settings are read without an exception.
        def problems_or_nothing(settings: dict[str, str]) -> list[str]:
            try:
                load_controller_config(settings)
            except ConfigError as caught:
                return list(caught.problems)
            return []

        port_message = (
            "{} must be an https:// URL with no path, user or query (http:// only to a "
            "loopback address), and must name a port from 1 to 65535"
        )
        for port, refused in (
            ("99999", True),
            ("abc", True),
            ("0", True),
            ("443", False),
            ("", False),
        ):
            with self.subTest(port=port):
                archive_problems = problems_or_nothing(
                    {
                        **base(),
                        **archive(NEST_ARCHIVE_S3_ENDPOINT=f"https://files.example.test:{port}"),
                    }
                )
                files_problems = self.problems(
                    {**store(), "NEST_FILES_S3_ENDPOINT": f"https://files.example.test:{port}"}
                )
                if refused:
                    self.assertEqual(
                        archive_problems, [port_message.format("NEST_ARCHIVE_S3_ENDPOINT")]
                    )
                    self.assertEqual(
                        files_problems,
                        [port_message.format("NEST_FILES_S3_ENDPOINT"), REFUSAL],
                    )
                else:
                    self.assertEqual(archive_problems, [])
                    self.assertEqual(files_problems, [REFUSAL])

    def test_a_host_in_brackets_that_is_not_closed_is_refused_for_both_stores(self):
        # `urlsplit` raises on it, before the port is read. The problem is reported
        # with the message of a port that cannot be used, and the settings are read
        # without an exception. A host in brackets that is closed is taken.
        port_message = (
            "{} must be an https:// URL with no path, user or query (http:// only to a "
            "loopback address), and must name a port from 1 to 65535"
        )
        for host, refused in (
            ("[::1", True),
            ("[::1]:443", False),
            ("[::1]:99999", True),
            ("[files.example.test]:443", True),
        ):
            with self.subTest(host=host):
                endpoint = f"https://{host}"
                try:
                    load_controller_config({**base(), **archive(NEST_ARCHIVE_S3_ENDPOINT=endpoint)})
                    archive_problems = []
                except ConfigError as caught:
                    archive_problems = list(caught.problems)
                files_problems = self.problems({**store(), "NEST_FILES_S3_ENDPOINT": endpoint})
                if refused:
                    self.assertEqual(
                        archive_problems, [port_message.format("NEST_ARCHIVE_S3_ENDPOINT")]
                    )
                    self.assertEqual(
                        files_problems,
                        [port_message.format("NEST_FILES_S3_ENDPOINT"), REFUSAL],
                    )
                else:
                    self.assertEqual(archive_problems, [])
                    self.assertEqual(files_problems, [REFUSAL])

    def test_the_archive_still_starts_with_its_own_settings(self):
        # Both backends read their settings through one reader now.
        config = load_controller_config({**base(), **archive()})
        s3 = config.archive_s3
        assert s3 is not None
        self.assertEqual(
            (s3.bucket, s3.region, s3.endpoint_url, s3.access_key_id),
            (ARCHIVE_BUCKET, "us-east-1", "https://files.example.test", "archive-key"),
        )
        self.assertEqual((config.files_backend, config.files_link_seconds), ("none", 900))


class FilesConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        # No test may read a real config file of the machine.
        missing = os.path.join(self.directory.name, "absent", "nest.toml")
        patcher = mock.patch.object(config_file, "DEFAULT_CONFIG_FILE", missing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def parse(self, text: str) -> tuple[dict[str, tuple[str, str]], list[str]]:
        return config_file.parse_file(tomllib.loads(text))

    def file_values(self, text: str) -> dict[str, str]:
        values, problems = self.parse(text)
        self.assertEqual(problems, [])
        return {name: value[0] for name, value in values.items() if name.startswith("NEST_FILES")}

    def test_the_two_sections_are_read_into_the_settings(self):
        self.assertEqual(
            self.file_values(
                f"""
[files]
backend = "s3"
link_seconds = 120
project_bytes = 1000000000
retention_days = 7

[files.s3]
bucket = "{BUCKET}"
region = "us-east-1"
endpoint = "https://files.example.test"
path_style = true
access_key_id = "testing"
encryption_at_rest = true
"""
            ),
            {
                "NEST_FILES_BACKEND": "s3",
                "NEST_FILES_LINK_SECONDS": "120",
                "NEST_FILES_PROJECT_BYTES": "1000000000",
                "NEST_FILES_RETENTION_DAYS": "7",
                "NEST_FILES_S3_BUCKET": BUCKET,
                "NEST_FILES_S3_REGION": "us-east-1",
                "NEST_FILES_S3_ENDPOINT": "https://files.example.test",
                "NEST_FILES_S3_PATH_STYLE": "true",
                "NEST_FILES_S3_ACCESS_KEY_ID": "testing",
                "NEST_FILES_S3_ENCRYPTION_AT_REST": "true",
            },
        )

    def test_a_value_of_the_wrong_type_is_refused_in_the_file(self):
        # The file checks the type of a value; the settings check what the value says.
        for text, key in (
            ('[files]\nlink_seconds = "many"', "files.link_seconds"),
            ('[files]\nretention_days = "week"', "files.retention_days"),
            ("[files]\nproject_bytes = 1.5", "files.project_bytes"),
            ("[files]\nlink_seconds = 1.5", "files.link_seconds"),
            ('[files.s3]\npath_style = "yes"', "files.s3.path_style"),
            ("[files.s3]\nencryption_at_rest = 1", "files.s3.encryption_at_rest"),
            ("[files]\nbackend = 1", "files.backend"),
        ):
            with self.subTest(text=text):
                values, problems = self.parse(text)
                self.assertTrue(any(key in p for p in problems), (values, problems))

    def test_the_secret_key_is_refused_in_the_file(self):
        values, problems = self.parse(
            f'[files.s3]\nsecret_access_key = "testing-secret-canary"\nbucket = "{BUCKET}"'
        )
        self.assertEqual(set(values), {"NEST_FILES_S3_BUCKET"})
        self.assertTrue(problems, problems)
        self.assertNotIn("testing-secret-canary", repr(problems))

    def test_a_value_out_of_range_in_the_file_is_refused_by_the_settings(self):
        # The file takes the number; the settings refuse it when the Controller loads them.
        self.assertEqual(
            self.file_values("[files]\nlink_seconds = 30"),
            {"NEST_FILES_LINK_SECONDS": "30"},
        )
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(
                {**base(), "NEST_FILES_LINK_SECONDS": "30", "NEST_FILES_BACKEND": "local"}
            )
        self.assertCountEqual(
            caught.exception.problems,
            [
                "NEST_FILES_LINK_SECONDS must be a whole number of at least 60, got '30'",
                "NEST_FILES_BACKEND must be one of none, s3, got 'local'",
            ],
        )

    def test_the_file_and_the_environment_together_end_in_the_refusal(self):
        # The file names the store; the environment holds the secret. The settings are
        # checked after the file's values are placed in the environment.
        environ = {**base(), "NEST_FILES_S3_SECRET_ACCESS_KEY": "testing-secret-canary"}
        path = os.path.join(self.directory.name, "nest.toml")
        Path(path).write_text(
            f"""
[files]
backend = "s3"

[files.s3]
bucket = "{BUCKET}"
region = "us-east-1"
access_key_id = "testing"
encryption_at_rest = true
""",
            encoding="utf-8",
        )
        resolution = config_file.resolve({config_file.CONFIG_FILE_ENV: path, **environ})
        config_file.apply(resolution, environ)
        self.assertEqual(environ["NEST_FILES_BACKEND"], "s3")
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(environ)
        self.assertEqual(list(caught.exception.problems), [REFUSAL])
        self.assertNotIn("testing-secret-canary", str(caught.exception))
