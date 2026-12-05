# SPDX-License-Identifier: Apache-2.0
"""A shell opened in the app's container works as typed, and its welcome never lies.

`docker/profile.sh` becomes /etc/profile.d/fullfinity.sh in the image. An interactive login
shell there (Deploy's shell access, a self-hoster's `docker exec -it ... bash -l`) gets psql's
connection variables and a welcome that lists commands. Nothing would notice a welcome naming a
flag the CLI no longer has — it prints either way, and the person who types it is the first to
find out — so every command it prints is parsed here against the CLI's own grammar. The CLI
falls back to FULLFINITY_CONFIG_PATH (which the image sets) so those commands need no `-c`.
"""
import os
import re
import shlex
import subprocess
import sys
import tempfile
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

from fullfinity.engine.testing import TestCase

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
_SERVER = os.path.join(_ROOT, "fullfinity-server")
_PROFILE = os.path.join(_ROOT, "docker", "profile.sh")

# What a reader substitutes for each placeholder the welcome shows.
_SAMPLES = {"<db>": "acme", "<module>": "sales", "<email>": "someone@example.com"}

_DB_ENV = {"DB_HOST": "db", "DB_PORT": "5433", "DB_USERNAME": "ff_role", "DB_PASSWORD": "s3cret pw"}


def _server():
    loader = SourceFileLoader("fullfinity_server_under_test", _SERVER)
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _base_env(**extra):
    """A clean environment: no PG* or DB_* from whoever runs the tests."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PG", "DB_")) and k != "FULLFINITY_CONFIG_PATH"}
    env.update(extra)
    return env


def _run_profile(interactive, env, then="true"):
    """Source the profile in a bash with no rc files and run `then`: (what they printed, the
    environment they left)."""
    marker = "----ENV----"
    flags = ["--norc", "--noprofile"] + (["-i"] if interactive else [])
    script = f'. "$1"; {then}; echo {marker}; env'
    done = subprocess.run(["bash", *flags, "-c", script, "bash", _PROFILE], env=env,
                          capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    shown, _, rest = done.stdout.partition(marker + "\n")
    environ = dict(line.split("=", 1) for line in rest.splitlines() if "=" in line)
    return shown, environ


class TestConfigFallback(TestCase):
    def test_c_wins_then_the_environment(self):
        server = _server()
        self.assertEqual(server.config_path_from("a.yaml", {"FULLFINITY_CONFIG_PATH": "b.yaml"}), "a.yaml")
        self.assertEqual(server.config_path_from(None, {"FULLFINITY_CONFIG_PATH": "b.yaml"}), "b.yaml")
        self.assertIsNone(server.config_path_from(None, {}))
        self.assertIsNone(server.config_path_from(None, {"FULLFINITY_CONFIG_PATH": ""}))

    def test_the_cli_runs_without_c_when_the_environment_names_the_file(self):
        missing = os.path.join(tempfile.gettempdir(), "no-such-fullfinity-config.yaml")
        done = subprocess.run([sys.executable, _SERVER, "new", "x"], cwd=_ROOT, capture_output=True,
                              text=True, timeout=120, env=_base_env(FULLFINITY_CONFIG_PATH=missing))
        # It got as far as loading the file the environment named.
        self.assertIn(missing, done.stderr)

    def test_without_either_it_says_how_to_give_one(self):
        done = subprocess.run([sys.executable, _SERVER, "new", "x"], cwd=_ROOT, capture_output=True,
                              text=True, timeout=120, env=_base_env())
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("FULLFINITY_CONFIG_PATH", done.stderr)


class TestShellProfile(TestCase):
    def test_a_non_interactive_shell_gets_nothing(self):
        shown, environ = _run_profile(False, _base_env(**_DB_ENV))
        self.assertEqual(shown, "")
        self.assertFalse({k for k in environ if k.startswith("PG")}, environ)

    def test_psql_variables_come_from_the_app_database_settings_only(self):
        _, without = _run_profile(True, _base_env())
        _, with_db = _run_profile(True, _base_env(**_DB_ENV))
        self.assertFalse({k for k in without if k.startswith("PG")}, "PG* set with no DB_* to map")
        added = {k: v for k, v in with_db.items() if k not in without and not k.startswith("DB_")}
        self.assertEqual(added, {"PGHOST": "db", "PGPORT": "5433", "PGUSER": "ff_role",
                                 "PGPASSWORD": "s3cret pw"})

    def test_a_psql_variable_already_set_is_kept(self):
        _, environ = _run_profile(True, _base_env(PGHOST="elsewhere", **_DB_ENV))
        self.assertEqual(environ["PGHOST"], "elsewhere")

    def _welcome(self, **extra):
        shown, _ = _run_profile(True, _base_env(**extra))
        return shown

    def test_the_welcome_lists_the_databases_psql_reports(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            fake = os.path.join(bin_dir, "psql")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nprintf 'acme\\nacme_staging\\n'\n")
            os.chmod(fake, 0o755)
            shown = self._welcome(PATH=f"{bin_dir}:{os.environ['PATH']}")
        self.assertIn("Databases here: acme, acme_staging", shown)

    def test_the_welcome_is_plain_short_ascii(self):
        shown = self._welcome(PATH="/usr/bin:/bin")  # no psql reachable: the line is skipped
        self.assertNotIn("Databases here", shown)
        self.assertTrue(shown.isascii(), "non-ASCII in the welcome")
        self.assertNotIn("\x1b", shown)
        lines = shown.splitlines()
        self.assertLessEqual(len(lines), 18, shown)
        self.assertFalse([line for line in lines if len(line) > 80], "lines over 80 columns")

    def test_help_shows_it_again_and_keeps_bash_help(self):
        shown, _ = _run_profile(True, _base_env(), then="help; help cd")
        self.assertEqual(shown.count("Type help to see this again."), 2)
        self.assertIn("cd: cd [", shown)

    def test_every_command_it_prints_works(self):
        """Parsed by the CLI's own parser, so a renamed flag or subcommand fails here."""
        shown = self._welcome()
        commands = [re.split(r"\s{2,}", line.strip())[0] for line in shown.splitlines()
                    if line.startswith("  ") and line.split()[0] in ("fullfinity", "psql")]
        cli = [c for c in commands if c.startswith("fullfinity ")]
        self.assertGreaterEqual(len(cli), 4, shown)
        self.assertIn("psql <db>", commands)
        parser = _server().build_parser()
        seen = set()
        for command in cli:
            argv = [_SAMPLES.get(word, word) for word in shlex.split(command)[1:]]
            self.assertFalse([w for w in argv if w.startswith("<")], f"unknown placeholder: {command}")
            try:
                args = parser.parse_args(argv)
            except SystemExit:
                self.fail(f"the welcome advertises a command the CLI refuses: {command}")
            if args.install or args.update:
                # A module operation must not go on to start a second server in the container.
                self.assertTrue(args.init_only, f"{command} would start a server")
            seen.add(args.command or ("install" if args.install else "update" if args.update else None))
        self.assertEqual(seen, {"install", "update", "password", "shell"})

    def test_the_image_installs_it_and_names_the_config(self):
        with open(os.path.join(_ROOT, "Dockerfile")) as f:
            dockerfile = f.read()
        self.assertIn("COPY docker/profile.sh /etc/profile.d/fullfinity.sh", dockerfile)
        self.assertIn("ENV FULLFINITY_CONFIG_PATH=/app/config.yaml", dockerfile)


class TestCommandsBesideALiveServer(TestCase):
    """A module update, `password` or `shell` typed in a running server's container must not clear
    Valkey's websocket and job-runner databases: they hold that live server's connections and job
    locks. Only starting a server (or `test`) clears them."""

    def test_only_starting_a_server_or_testing_clears_live_state(self):
        server = _server()
        parse = server.build_parser().parse_args
        base = ["-c", "config.yaml"]
        clears = server.clears_live_server_state
        self.assertTrue(clears(parse(base)))                                   # starts a server
        self.assertTrue(clears(parse(base + ["test"])))
        for beside_a_live_server in (
            ["-db", "acme", "-u", "sales", "--init-only"],
            ["-db", "acme", "-i", "sales", "--init-only"],
            ["--rebuild", "--init-only"],
            ["password", "--db", "acme", "--email", "a@b.c"],
            ["shell", "--db", "acme"],
            ["check"],
        ):
            self.assertFalse(clears(parse(base + beside_a_live_server)), beside_a_live_server)


class TestHealthChecksStayOutOfTheLog(TestCase):
    """A monitor asks every 30 seconds; a passing answer logged buried the app's own lines."""

    def test_only_a_passing_health_check_is_quiet(self):
        from fullfinity.engine.middleware import quiet_request
        self.assertTrue(quiet_request("/api/health", 200))
        self.assertTrue(quiet_request("/health", 200))
        self.assertFalse(quiet_request("/api/health", 503))     # a failing one is news
        self.assertFalse(quiet_request("/api/health/x", 200))
        self.assertFalse(quiet_request("/web/login", 200))
