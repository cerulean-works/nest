"""Client connection profiles in `~/.config/nest/config.toml` (#393)."""

import io
import os
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from nest import cli
from nest.config import (
    HOSTED_GRPC_ADDRESS,
    ConfigError,
    apply_client_profile,
    load_cli_auth_config,
    load_client_config,
    load_client_profiles,
)

ORIGIN = "https://nest.example.com"
PROJECT = "11111111-2222-4333-8444-555555555555"
MAIN = f"""
[profiles.main]
controller_address = "controller.example.com:50051"
controller_tls = true
auth_url = "{ORIGIN}"
project_id = "{PROJECT}"
rpc_timeout = 30

[profiles.pinned]
project_id = "{PROJECT}"
"""


class ClientProfileTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.path = Path(self.home.name, "nest", "config.toml")

    def env(self, **values):
        return {"XDG_CONFIG_HOME": self.home.name, **values}

    def write(self, text):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(text)

    def test_no_file_changes_nothing(self):
        env = self.env(NEST_PROFILE="local")
        self.assertIs(apply_client_profile(env), env)
        self.assertEqual(load_client_config(env).profile, "local")

    def test_named_profile_fills_the_client_settings(self):
        self.write(MAIN)
        env = self.env(NEST_PROFILE="Main")
        config = load_client_config(env)
        self.assertEqual(config.address, "controller.example.com:50051")
        self.assertTrue(config.tls)
        self.assertEqual(config.auth_url, ORIGIN)
        self.assertEqual(config.project_id, PROJECT)
        self.assertEqual(config.rpc_timeout, 30)
        self.assertEqual(load_cli_auth_config(env).url, ORIGIN)

    def test_file_selection_and_env_override_per_key(self):
        self.write('profile = "main"\n' + MAIN)
        other = "99999999-2222-4333-8444-555555555555"
        config = load_client_config(self.env(NEST_PROJECT_ID=other))
        self.assertEqual(config.address, "controller.example.com:50051")
        self.assertEqual(config.project_id, other)

    def test_stale_controller_settings_are_refused_for_a_saved_profile(self):
        self.write('profile = "main"\n' + MAIN)
        env = self.env(NEST_CONTROLLER_ADDRESS="127.0.0.1:50051")
        with self.assertRaisesRegex(ConfigError, "Profile main .* unset NEST_CONTROLLER_ADDRESS"):
            load_client_config(env)
        # A saved built-in profile behaves as NEST_PROFILE does.
        self.write('profile = "hosted"\n')
        with self.assertRaisesRegex(ConfigError, "NEST_PROFILE=hosted fixes the Controller"):
            load_client_config(env)
        self.write('profile = "local"\n')
        self.assertEqual(load_client_config(env).address, "127.0.0.1:50051")

    def test_explicit_profile_never_mixes_controllers(self):
        self.write(MAIN)
        env = self.env(NEST_PROFILE="main", NEST_AUTH_URL="https://nest.cerulean.works")
        with self.assertRaisesRegex(ConfigError, "unset NEST_AUTH_URL"):
            load_client_config(env)

    def test_profile_without_controller_keeps_the_default(self):
        self.write(MAIN)
        config = load_client_config(self.env(NEST_PROFILE="pinned"))
        self.assertEqual(config.address, HOSTED_GRPC_ADDRESS)
        self.assertEqual(config.project_id, PROJECT)

    def test_file_selects_a_built_in_profile(self):
        self.write('profile = "local"\n')
        self.assertEqual(load_client_config(self.env()).profile, "local")
        # NEST_PROFILE still wins over the file.
        self.assertEqual(load_client_config(self.env(NEST_PROFILE="hosted")).profile, "hosted")

    def test_unknown_profile_and_invalid_files_are_refused(self):
        self.write(MAIN)
        with self.assertRaisesRegex(ConfigError, "one of hosted, local, main, pinned"):
            load_client_config(self.env(NEST_PROFILE="release"))
        for text, problem in (
            ("[profiles.main]\nservice_token = 'x'\n", "unknown key 'service_token'"),
            ("[profiles.hosted]\nproject_id = 'x'\n", "built in"),
            ("profile = 'nope'\n", "not hosted, local or a defined profile"),
            ("profiles = 1\n", "profiles must be tables"),
            ("color = 'blue'\n", "unknown key 'color'"),
            ("[profiles.main\n", "config.toml"),
        ):
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaisesRegex(ConfigError, problem):
                    load_client_profiles(self.env())

    def run_cli(self, *argv, **env):
        out, err = io.StringIO(), io.StringIO()
        environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
        with (
            unittest.mock.patch.dict(os.environ, {**environ, **self.env(**env)}, clear=True),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            status = cli.main(list(argv))
        return status, out.getvalue(), err.getvalue()

    def test_profile_use_keeps_the_rest_of_the_file(self):
        self.write("# my profiles\n" + MAIN)
        status, out, _ = self.run_cli("profile", "use", "main")
        self.assertEqual(status, 0, out)
        text = self.path.read_text()
        self.assertTrue(text.startswith("# my profiles\n"))
        self.assertIn('profile = "main"\n[profiles.main]', text)
        self.assertEqual(load_client_profiles(self.env()).selected, "main")
        self.run_cli("profile", "use", "local")
        self.assertEqual(self.path.read_text().count("profile = "), 1)
        status, out, _ = self.run_cli("profile", "list")
        self.assertEqual(status, 0)
        self.assertIn("* local", out)
        self.assertIn("  main", out)

    def test_profile_use_after_a_last_line_without_newline(self):
        # Review of #406: the entry was appended onto the last line.
        for text in ("# my profiles", 'profile = "main"\n' + MAIN.rstrip() + "\n# end"):
            with self.subTest(text=text):
                self.write(text)
                status, _, err = self.run_cli("profile", "use", "local")
                self.assertEqual(status, 0, err)
                self.assertEqual(load_client_profiles(self.env()).selected, "local")
        self.write(MAIN.rstrip())
        self.run_cli("profile", "use", "main")
        self.assertEqual(
            load_client_profiles(self.env()).profiles["main"]["NEST_PROJECT_ID"], PROJECT
        )

    def test_profile_use_keeps_a_symlink_and_the_mode(self):
        real = Path(self.home.name, "dotfiles.toml")
        real.write_text(MAIN)
        real.chmod(0o600)
        self.path.parent.mkdir()
        self.path.symlink_to(real)
        status, _, err = self.run_cli("profile", "use", "main")
        self.assertEqual(status, 0, err)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)
        self.assertIn('profile = "main"', real.read_text())

    def test_profile_use_refuses_an_edit_it_cannot_make_safely(self):
        # A multi-line value the line edit cannot replace: never write a wrong file.
        text = 'profile = """\nmain"""\n' + MAIN
        self.write(text)
        status, _, err = self.run_cli("profile", "use", "local")
        self.assertEqual(status, 2)
        self.assertIn("edit it by hand", err)
        self.assertEqual(self.path.read_text(), text)

    def test_profile_use_creates_the_file_and_refuses_unknown_names(self):
        status, _, _ = self.run_cli("profile", "use", "local")
        self.assertEqual(status, 0)
        self.assertEqual(self.path.read_text(), 'profile = "local"\n')
        status, _, err = self.run_cli("profile", "use", "release")
        self.assertEqual(status, 2)
        self.assertIn("not a profile", err)
        _, _, err = self.run_cli("profile", "use", "hosted", NEST_PROFILE="local")
        self.assertIn("NEST_PROFILE=local is set here and wins", err)


if __name__ == "__main__":
    unittest.main()
