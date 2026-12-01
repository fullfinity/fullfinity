# SPDX-License-Identifier: Apache-2.0
"""SECRET_KEY is required — read without a fallback, and refused at startup when absent or a
placeholder.

The failure this pins was silent. Several signers read `get_config("SECRET_KEY", "<literal>")`,
so an install that forgot its key ran normally while signing file URLs, page notices, proof-of-
work challenges, campaign consent links and per-tenant database passwords with a string printed
in this repository. Nothing ever raised. Now every signer reads it through `require_secret`, and
the server refuses to start without a real one.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k signing_secrets
"""
import os

from fullfinity.engine import config as config_module
from fullfinity.engine.config import (
    SIGNING_SECRETS,
    check_signing_secrets,
    is_placeholder_secret,
    require_secret,
)
from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.testing import TestCase

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


class _ConfigPatch:
    """Set or remove config keys for one test, restoring them afterwards."""

    def __init__(self, test):
        self.test = test

    def set(self, key, value):
        cfg = config_module.GLOBAL_CONFIG
        had, saved = key in cfg, cfg.get(key)

        def restore():
            if had:
                cfg[key] = saved
            else:
                cfg.pop(key, None)

        self.test.addCleanup(restore)
        if value is None:
            cfg.pop(key, None)
        else:
            cfg[key] = value


class TestPlaceholderDetection(TestCase):
    async def test_published_stand_ins_are_placeholders(self):
        for value in (
            None, "", "   ", "change-me", "change-me-in-production", "CHANGE-ME",
            "CHANGE-ME-generate-a-random-secret-key", "your-secret-key-here", "secret", "...",
        ):
            self.assertTrue(is_placeholder_secret(value), repr(value))

    async def test_real_values_are_not(self):
        for value in (
            "3f9c1a7be0d24c55a8e1f0b96c2d7e41", "ci-ephemeral-secret-not-a-credential",
            "preview-pr12-4b1e9c",
        ):
            self.assertFalse(is_placeholder_secret(value), value)


class TestStartupCheck(TestCase):
    async def test_the_test_config_has_real_secrets(self):
        """The harness itself must pass the check it enforces."""
        check_signing_secrets()

    async def _refuses_with(self, key, value):
        cfg = config_module.GLOBAL_CONFIG
        had, saved = key in cfg, cfg.get(key)
        try:
            if value is None:
                cfg.pop(key, None)
            else:
                cfg[key] = value
            with self.assertRaises(ConfigurationError) as caught:
                check_signing_secrets()
            self.assertIn(key, str(caught.exception))
        finally:
            if had:
                cfg[key] = saved
            else:
                cfg.pop(key, None)

    async def test_a_missing_key_refuses_to_start(self):
        for key in SIGNING_SECRETS:
            await self._refuses_with(key, None)

    async def test_an_empty_key_refuses_to_start(self):
        for key in SIGNING_SECRETS:
            await self._refuses_with(key, "")

    async def test_a_placeholder_key_refuses_to_start(self):
        for key in SIGNING_SECRETS:
            await self._refuses_with(key, "CHANGE-ME-generate-a-random-secret-key")
            await self._refuses_with(key, "change-me-in-production")

    async def test_both_entry_points_run_the_check(self):
        """`fullfinity-server` asks in the master before forking; `fullfinity/main.py` asks when
        the ASGI app loads. Either one missing lets a server start on a forgotten key."""
        with open(os.path.join(_REPO, "fullfinity-server"), encoding="utf-8") as handle:
            server = handle.read()
        start = server.index("# Start the server")
        self.assertIn("check_signing_secrets()", server[:start][-2000:])

        with open(os.path.join(_REPO, "fullfinity", "main.py"), encoding="utf-8") as handle:
            main = handle.read()
        self.assertLess(
            main.index("load_config(config_path)"), main.index("check_signing_secrets()"),
        )


class TestNoSignerFallsBack(TestCase):
    """Each signer that used to carry a fallback literal now refuses without a key."""

    def _unset(self, *keys):
        patch = _ConfigPatch(self)
        for key in ("SECRET_KEY",) + keys:
            patch.set(key, None)

    async def test_require_secret_names_the_key(self):
        self._unset()
        with self.assertRaises(ConfigurationError) as caught:
            require_secret("SECRET_KEY")
        self.assertIn("SECRET_KEY", str(caught.exception))

    async def test_file_urls(self):
        from fullfinity.engine.utils import file_url_signature

        self._unset()
        with self.assertRaises(ConfigurationError):
            file_url_signature(1, 2)

    async def test_page_toasts(self):
        from fullfinity.engine.page_toast import _sign

        self._unset()
        with self.assertRaises(ConfigurationError):
            _sign("payload")

    async def test_tenant_database_passwords(self):
        from fullfinity.engine.db import tenant_db_password

        self._unset("NODE_DB_ROLE_SECRET")
        with self.assertRaises(ConfigurationError):
            tenant_db_password("anydb")

    async def test_a_dedicated_tenant_role_secret_still_works_alone(self):
        from fullfinity.engine.db import tenant_db_password

        self._unset()
        _ConfigPatch(self).set("NODE_DB_ROLE_SECRET", "node-role-secret-value")
        self.assertEqual(len(tenant_db_password("anydb")), 64)

    async def test_proof_of_work_challenges(self):
        from fullfinity.engine.altcha import _hmac_key

        self._unset("ALTCHA_HMAC_KEY")
        with self.assertRaises(ConfigurationError):
            _hmac_key()

    async def test_encrypted_fields(self):
        from fullfinity.engine.encryption import _fernet

        _fernet.cache_clear()
        self.addCleanup(_fernet.cache_clear)
        self._unset()
        with self.assertRaises(ConfigurationError):
            _fernet()

    async def test_no_engine_or_module_code_reads_a_secret_with_a_fallback(self):
        """The pattern itself, so a new signer cannot reintroduce it."""
        import re

        pattern = re.compile(
            r"""get_config\(\s*["'](SECRET_KEY|REFRESH_SECRET_KEY)["']\s*,"""
        )
        offenders = []
        for root_name in ("fullfinity", "custom"):
            root = os.path.join(_REPO, root_name)
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in ("__pycache__", "node_modules", "static")]
                for name in filenames:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    if os.path.samefile(path, __file__):
                        continue  # this file quotes the pattern in its own docstring
                    with open(path, encoding="utf-8", errors="ignore") as handle:
                        for lineno, line in enumerate(handle, 1):
                            if pattern.search(line):
                                offenders.append(f"{os.path.relpath(path, _REPO)}:{lineno}")
        self.assertEqual(
            offenders, [],
            f"read SECRET_KEY through require_secret(), not with a default: {offenders}",
        )
