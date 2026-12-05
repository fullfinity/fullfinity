# SPDX-License-Identifier: Apache-2.0
"""The database-management plane must never be reachable without the control panel key.

These endpoints create, delete, back up and restore whole databases, and spawn CI build
subprocesses. They cannot use `requires_internal` — they run before any database exists to
authenticate a user against — so they are gated by a server-level key instead.

The sweep at the bottom is the part that matters long-term: it fails when a NEW endpoint is
added to this plane without a gate, which is exactly how the plane came to be open in the
first place.
"""

import os
import tempfile

import yaml
import time
from pathlib import Path

from starlette.requests import Request

from fullfinity.engine import config as config_module
from fullfinity.engine.testing import TestCase
from fullfinity.engine import control_panel_key as cpk
from fullfinity.engine import control_panel_session as cps
from fullfinity.engine.base import *


def _request(headers: dict | None = None, cookies: dict | None = None) -> Request:
    """A bare ASGI request carrying only the headers/cookies the gate reads."""
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        jar = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw.append((b"cookie", jar.encode()))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


class ControlPanelKeyTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self._saved = config_module.GLOBAL_CONFIG.get(cpk.CONFIG_KEY)
        self._saved_env = os.environ.pop(cpk.ENV_VAR, None)
        config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = "correct-horse-battery-staple"

    async def tearDown(self):
        if self._saved is None:
            config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
        else:
            config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = self._saved
        if self._saved_env is not None:
            os.environ[cpk.ENV_VAR] = self._saved_env
        await super().tearDown()

    async def test_key_verification_accepts_only_the_exact_key(self):
        self.assertTrue(cpk.verify_key("correct-horse-battery-staple"))
        self.assertFalse(cpk.verify_key("Correct-horse-battery-staple"))
        self.assertFalse(cpk.verify_key("correct-horse-battery-stapl"))
        self.assertFalse(cpk.verify_key("correct-horse-battery-staple "))
        self.assertFalse(cpk.verify_key(""))
        self.assertFalse(cpk.verify_key(None))

    async def test_no_key_configured_verifies_nothing(self):
        """With no key in force the plane is closed — it does not fall open to a default."""
        config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
        saved_env = os.environ.pop(cpk.ENV_VAR, None)
        try:
            self.assertIsNone(cpk.get_control_panel_key())
            self.assertFalse(cpk.verify_key(""))
            self.assertFalse(cpk.verify_key("anything"))
            # Notably NOT the SECRET_KEY fallback literal, which is published.
            self.assertFalse(cpk.verify_key("change-me-in-production"))
        finally:
            if saved_env is not None:
                os.environ[cpk.ENV_VAR] = saved_env

    async def test_gate_rejects_a_request_with_no_credentials(self):
        with self.assertRaises(Exception) as ctx:
            await cpk.requires_control_panel(_request())
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_gate_rejects_a_wrong_key(self):
        with self.assertRaises(Exception) as ctx:
            await cpk.requires_control_panel(_request({cpk.KEY_HEADER: "guess"}))
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_gate_accepts_the_key_header(self):
        await cpk.requires_control_panel(_request({cpk.KEY_HEADER: "correct-horse-battery-staple"}))

    async def test_gate_accepts_a_valid_session_cookie(self):
        token = cps.issue_session_cookie()
        await cpk.requires_control_panel(_request(cookies={cpk.SESSION_COOKIE: token}))

    async def test_gate_reports_503_when_no_key_is_in_force(self):
        """A closed plane says so, rather than looking like a bad password."""
        config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
        saved_env = os.environ.pop(cpk.ENV_VAR, None)
        try:
            with self.assertRaises(Exception) as ctx:
                await cpk.requires_control_panel(_request({cpk.KEY_HEADER: "x"}))
            self.assertEqual(ctx.exception.status_code, 503)
        finally:
            if saved_env is not None:
                os.environ[cpk.ENV_VAR] = saved_env


class ControlPanelSessionTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self._saved = config_module.GLOBAL_CONFIG.get(cpk.CONFIG_KEY)
        self._saved_env = os.environ.pop(cpk.ENV_VAR, None)
        config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = "a-key-for-sessions"

    async def tearDown(self):
        if self._saved is None:
            config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
        else:
            config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = self._saved
        if self._saved_env is not None:
            os.environ[cpk.ENV_VAR] = self._saved_env
        await super().tearDown()

    async def test_session_round_trip(self):
        self.assertTrue(cps.verify_session_cookie(cps.issue_session_cookie()))

    async def test_tampered_signature_is_rejected(self):
        token = cps.issue_session_cookie()
        payload, _, signature = token.partition(".")
        self.assertFalse(cps.verify_session_cookie(f"{payload}.{signature[:-4]}AAAA"))

    async def test_tampered_payload_is_rejected(self):
        """A forged expiry cannot ride in on someone else's signature."""
        import base64
        import json

        token = cps.issue_session_cookie()
        _, _, signature = token.partition(".")
        forged = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 10**9}).encode())
        self.assertFalse(cps.verify_session_cookie(f"{forged.decode().rstrip('=')}.{signature}"))

    async def test_malformed_tokens_are_rejected(self):
        for bad in ("", "nodot", ".", "a.b", "...", None):
            self.assertFalse(cps.verify_session_cookie(bad), bad)

    async def test_expired_session_is_rejected(self):
        original = cps.SESSION_TTL_SECONDS
        try:
            cps.SESSION_TTL_SECONDS = -1  # already expired when minted
            self.assertFalse(cps.verify_session_cookie(cps.issue_session_cookie()))
        finally:
            cps.SESSION_TTL_SECONDS = original

    async def test_rotating_the_key_invalidates_outstanding_sessions(self):
        token = cps.issue_session_cookie()
        self.assertTrue(cps.verify_session_cookie(token))
        config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = "rotated-key"
        self.assertFalse(cps.verify_session_cookie(token))


class ControlPanelKeyMintingTest(TestCase):
    """A minted key must reach every worker, persist, and never land in a tracked file."""

    async def setUp(self):
        await super().setUp()
        self._saved_key = config_module.GLOBAL_CONFIG.get(cpk.CONFIG_KEY)
        self._saved_env = os.environ.get(cpk.ENV_VAR)
        self._saved_cfg = os.environ.get("FULLFINITY_CONFIG_PATH")
        self._saved_flag = os.environ.get(cpk.CONTAINER_FLAG)
        config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
        os.environ.pop(cpk.ENV_VAR, None)
        os.environ.pop(cpk.CONTAINER_FLAG, None)

    async def tearDown(self):
        for name, saved in (
            (cpk.ENV_VAR, self._saved_env),
            ("FULLFINITY_CONFIG_PATH", self._saved_cfg),
            (cpk.CONTAINER_FLAG, self._saved_flag),
        ):
            if saved is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = saved
        if self._saved_key is None:
            config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
        else:
            config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = self._saved_key
        await super().tearDown()

    def _sandbox(self, tmp, container: bool):
        """Point the key machinery at a throwaway config, in or out of a container."""
        cfg = Path(tmp) / "config.yaml"
        cfg.write_text("# a comment operators maintain\nWORKERS: 4\n", encoding="utf-8")
        os.environ["FULLFINITY_CONFIG_PATH"] = str(cfg)
        if container:
            os.environ[cpk.CONTAINER_FLAG] = "1"
        else:
            os.environ.pop(cpk.CONTAINER_FLAG, None)
        return cfg, Path(tmp) / "config.local.yaml"

    async def test_outside_a_container_the_key_goes_to_the_gitignored_local_config(self):
        """`config.yaml` is commonly committed, so a developer's key must not land there."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg, local = self._sandbox(tmp, container=False)

            key = cpk.ensure_control_panel_key()

            self.assertTrue(key)
            self.assertIn(key, local.read_text(encoding="utf-8"))
            self.assertNotIn(key, cfg.read_text(encoding="utf-8"))

    async def test_inside_our_container_the_key_goes_to_the_mounted_config(self):
        """In the image, config.yaml is bind-mounted and durable while config.local.yaml is
        regenerated from the environment on every start — so the roles are reversed."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg, local = self._sandbox(tmp, container=True)

            key = cpk.ensure_control_panel_key()

            self.assertIn(key, cfg.read_text(encoding="utf-8"))
            self.assertFalse(local.exists())

    async def test_saving_appends_and_preserves_existing_comments(self):
        """A yaml.safe_load/safe_dump round-trip would strip every comment in the file."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg, local = self._sandbox(tmp, container=False)
            local.write_text("# keep me\nSECRET_KEY: 'shhh'  # and this note\n", encoding="utf-8")

            key = cpk.ensure_control_panel_key()

            body = local.read_text(encoding="utf-8")
            self.assertIn(key, body)
            self.assertIn("# keep me", body)
            self.assertIn("# and this note", body)
            self.assertIn("SECRET_KEY: 'shhh'", body)

    async def test_a_saved_key_is_read_back_on_the_next_boot(self):
        """The point of saving: it must not change under the operator between restarts."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg, local = self._sandbox(tmp, container=False)
            first = cpk.ensure_control_panel_key()

            # A later boot: nothing in memory or the environment, config re-read from disk.
            config_module.GLOBAL_CONFIG.pop(cpk.CONFIG_KEY, None)
            os.environ.pop(cpk.ENV_VAR, None)
            reloaded = yaml.safe_load(local.read_text(encoding="utf-8")) or {}

            self.assertEqual(reloaded.get(cpk.CONFIG_KEY), first)

    async def test_the_key_is_published_through_the_environment_for_the_workers(self):
        """Gunicorn is launched with a copy of the master's environment; this is what makes
        all N workers agree rather than each validating one request in N."""
        with tempfile.TemporaryDirectory() as tmp:
            self._sandbox(tmp, container=False)
            key = cpk.ensure_control_panel_key()
            self.assertEqual(os.environ[cpk.ENV_VAR], key)

    async def test_it_still_works_when_the_config_cannot_be_written(self):
        """A Kubernetes ConfigMap is always read-only. Degrade to environment-only rather
        than failing to start or leaving the plane closed."""
        with tempfile.TemporaryDirectory() as tmp:
            ro = Path(tmp) / "ro"
            ro.mkdir()
            (ro / "config.yaml").write_text("WORKERS: 1\n", encoding="utf-8")
            os.environ["FULLFINITY_CONFIG_PATH"] = str(ro / "config.yaml")
            os.chmod(ro, 0o500)
            try:
                key = cpk.ensure_control_panel_key()
                self.assertTrue(key)
                self.assertEqual(os.environ[cpk.ENV_VAR], key)
                self.assertTrue(cpk.verify_key(key))
            finally:
                os.chmod(ro, 0o700)

    async def test_the_key_is_never_written_into_the_filestore(self):
        """Backups tar the filestore off-box, so a credential must never be put there."""
        with tempfile.TemporaryDirectory() as tmp:
            self._sandbox(tmp, container=False)
            store = Path(tmp) / "filestore"
            store.mkdir()
            saved = config_module.GLOBAL_CONFIG.get("FILESTORE_PATH")
            config_module.GLOBAL_CONFIG["FILESTORE_PATH"] = str(store)
            try:
                cpk.ensure_control_panel_key()
                self.assertEqual(list(store.iterdir()), [])
            finally:
                if saved is None:
                    config_module.GLOBAL_CONFIG.pop("FILESTORE_PATH", None)
                else:
                    config_module.GLOBAL_CONFIG["FILESTORE_PATH"] = saved

    async def test_a_config_baked_into_the_image_is_reported_as_ephemeral(self):
        """A container's own filesystem is not durable across recreation.

        `/` is by definition on the container root filesystem, so saving there would be lost
        on the next `docker compose up`. Asserted against real device ids rather than a mock,
        so this tracks what the kernel actually reports.
        """
        os.environ[cpk.CONTAINER_FLAG] = "1"
        self.assertTrue(cpk._is_ephemeral(Path("/")))

    async def test_a_mounted_config_is_not_reported_as_ephemeral(self):
        """A bind mount is a separate filesystem. /proc is reliably one on Linux, so it
        stands in for any mount without depending on this machine's disk layout."""
        os.environ[cpk.CONTAINER_FLAG] = "1"
        self.assertFalse(cpk._is_ephemeral(Path("/proc")))

    async def test_outside_a_container_nothing_is_ephemeral(self):
        """There is no container layer to lose, so the warning must never fire on a host."""
        os.environ.pop(cpk.CONTAINER_FLAG, None)
        self.assertFalse(cpk._is_ephemeral(Path("/")))

    async def test_an_unreadable_path_is_not_called_ephemeral(self):
        """Only an affirmative answer warns — an unknown one must stay quiet."""
        os.environ[cpk.CONTAINER_FLAG] = "1"
        self.assertIsNone(cpk._shares_filesystem_with_root(Path("/nonexistent-xyz")))
        self.assertFalse(cpk._is_ephemeral(Path("/nonexistent-xyz")))

    async def test_an_explicitly_configured_key_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, local = self._sandbox(tmp, container=False)
            config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = "operator-chosen"

            self.assertEqual(cpk.ensure_control_panel_key(), "operator-chosen")
            self.assertFalse(local.exists(), "an operator's key must not be overwritten")

    async def test_a_key_from_the_environment_wins_over_one_minted_on_an_earlier_boot(self):
        """How a hosting platform hands a server its key (Fullfinity Deploy): `CONTROL_PANEL_KEY`
        in the container's environment, which the entrypoint writes into config.local.yaml. A
        server that minted and saved a key into config.yaml before must answer to the
        platform's from then on, and mint nothing: its customer can see only the platform's."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg, local = self._sandbox(tmp, container=True)
            with open(cfg, "a", encoding="utf-8") as fh:
                fh.write('CONTROL_PANEL_KEY: "minted-on-an-earlier-boot"\n')
            local.write_text(yaml.safe_dump({cpk.CONFIG_KEY: "issued-by-the-platform"}),
                             encoding="utf-8")
            saved = config_module.GLOBAL_CONFIG
            try:
                config_module.load_config(str(cfg))
                before = cfg.read_text(encoding="utf-8")

                self.assertEqual(cpk.ensure_control_panel_key(), "issued-by-the-platform")
                self.assertTrue(cpk.verify_key("issued-by-the-platform"))
                self.assertFalse(cpk.verify_key("minted-on-an-earlier-boot"))
                self.assertEqual(cfg.read_text(encoding="utf-8"), before, "nothing is minted")
                self.assertNotIn(cpk.ENV_VAR, os.environ)
            finally:
                config_module.GLOBAL_CONFIG = saved

    async def test_a_placeholder_is_treated_as_no_key_at_all(self):
        """The shipped config carries CHANGE-ME values. Accepting one would hand every
        install that skipped the line the same published credential."""
        config_module.GLOBAL_CONFIG[cpk.CONFIG_KEY] = "CHANGE-ME-generate-a-random-key"

        self.assertIsNone(cpk.get_control_panel_key())
        self.assertFalse(cpk.verify_key("CHANGE-ME-generate-a-random-key"))

    async def test_no_key_anywhere_means_the_plane_is_closed(self):
        """Fail closed — never a derived or defaulted value."""
        self.assertIsNone(cpk.get_control_panel_key())
        self.assertFalse(cpk.verify_key("anything"))
        # Notably NOT the SECRET_KEY fallback literal, which is published.
        self.assertFalse(cpk.verify_key("change-me-in-production"))


class ControlPanelRouteCoverageTest(TestCase):
    """Every route on this plane must carry the gate. This is the regression pin."""

    # Paths that act on databases or the host. Adding an endpoint under one of these
    # prefixes without `requires_control_panel` fails this test.
    GUARDED_PREFIXES = (
        "/create-database",
        "/delete-database",
        "/backup-database",
        "/restore-database",
        "/setup-options",
        "/api/ci/",
    )

    # Deliberately ungated, each for a stated reason.
    ALLOWED_OPEN = {
        # The compiled SPA shell — carries no data, and everything it can do is gated.
        "/web/control-panel",
        # The panel must be able to ask whether to render the key prompt.
        "/web/control-panel/status",
        # Where the key is exchanged for a session; it authenticates itself.
        "/web/control-panel/authenticate",
        "/web/control-panel/logout",
    }

    def _router_with_routes_registered(self):
        """The engine router, with the route modules imported so their paths are on it.

        The test process does not necessarily import these the way `main` does, and an
        empty router would make both sweeps below pass vacuously.
        """
        import fullfinity.engine.api.ci_runner  # noqa: F401
        import fullfinity.engine.api.database  # noqa: F401
        import fullfinity.engine.api.web  # noqa: F401
        from fullfinity.engine.router import router

        self.assertTrue(router.routes, "no routes registered — the sweep would be vacuous")
        return router

    async def test_every_database_management_route_is_gated(self):
        router = self._router_with_routes_registered()

        ungated = []
        for route in router.routes:
            path = getattr(route, "path", None)
            if not path or not path.startswith(self.GUARDED_PREFIXES):
                continue
            names = [d.dependency.__name__ for d in getattr(route, "dependencies", [])]
            if "requires_control_panel" not in names:
                ungated.append(f"{sorted(getattr(route, 'methods', []) or [])} {path}")

        self.assertEqual(
            ungated,
            [],
            "These database-management routes are reachable without the control panel key. "
            "Add dependencies=[Depends(requires_control_panel)] to each:\n  "
            + "\n  ".join(ungated),
        )

    async def test_the_open_control_panel_routes_are_exactly_the_expected_ones(self):
        """Pins the ungated set so a new unauthenticated route can't be added quietly."""
        router = self._router_with_routes_registered()

        open_paths = set()
        for route in router.routes:
            path = getattr(route, "path", None)
            if not path or not path.startswith("/web/control-panel"):
                continue
            names = [d.dependency.__name__ for d in getattr(route, "dependencies", [])]
            if "requires_control_panel" not in names:
                open_paths.add(path)

        self.assertEqual(open_paths, self.ALLOWED_OPEN)
