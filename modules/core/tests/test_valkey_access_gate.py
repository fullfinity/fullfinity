# SPDX-License-Identifier: Apache-2.0
"""The Valkey-access gate — module code must go through env.valstore(...), never the raw client.

The gate keeps module code (especially third-party app-store modules running in clients'
self-hosted environments) out of the engine-internal Valkey DBs that hold auth tokens, the ORM
cache, and cache-version counters. These tests pin its behaviour: the shipped repo is clean, the
scanner flags real raw-client access, it ignores the sanctioned surfaces, and the allowlist can't
grow silently.
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine import valkey_access_gate as gate


def _repo_root():
    # .../fullfinity/__init__.py -> .../fullfinity -> repo root
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestValkeyAccessGate(TestCase):
    def test_valkey_gate_repo_is_clean(self):
        # Every shipped module either goes through env.valstore(...) or is on the engine-owned
        # allowlist — so the gate finds nothing. A regression here means a module reached for the
        # raw client without being allowlisted (or an allowlisted module was dropped).
        violations = gate.check_valkey_access(_repo_root())
        self.assertEqual(violations, [], msg="\n".join(violations))

    def test_valkey_gate_flags_raw_import_and_use(self):
        src = (
            "from fullfinity.engine.valkey import get_async_valkey\n"
            "async def leak(env):\n"
            "    client = get_async_valkey('auth_valkey')\n"
            "    return await client.get('session:token')\n"
        )
        hits = gate._scan_source(src, "evil.py")
        symbols = {sym for _line, sym in hits}
        self.assertIn("get_async_valkey", symbols)
        # both the import line and the call site are reported
        self.assertGreaterEqual(len(hits), 2)

    def test_valkey_gate_flags_instance_registry_access(self):
        src = "from fullfinity.engine.valkey import ASYNC_VALKEY_INSTANCES\nx = ASYNC_VALKEY_INSTANCES['auth_valkey']\n"
        symbols = {sym for _line, sym in gate._scan_source(src, "evil.py")}
        self.assertIn("ASYNC_VALKEY_INSTANCES", symbols)

    def test_valkey_gate_ignores_sanctioned_surfaces(self):
        # env.valstore(...) and importing ValStore / DistributedLock are fine and must NOT flag.
        src = (
            "from fullfinity.engine.valkey import ValStore, DistributedLock\n"
            "async def ok(env):\n"
            "    store = env.valstore('crm')\n"
            "    await store.set('k', 1, ttl=60)\n"
            "    async with store.lock('job'):\n"
            "        pass\n"
        )
        self.assertEqual(gate._scan_source(src, "good.py"), [])

    def test_valkey_gate_allowlist_is_pinned(self):
        # Adding a module to the raw-client allowlist is a deliberate act — it must fail this test
        # first, forcing a reviewer to confirm the module really is engine-owned cache/realtime
        # plumbing, not an ordinary app that should use env.valstore(...).
        self.assertEqual(
            gate._VALKEY_RAW_ACCESS_ALLOWED,
            frozenset({"core", "pos", "helpdesk_livechat"}),
        )


class TestStartupEnforcement(TestCase):
    """The runtime seam (enforce_installed_module) — refuses to load a non-allowlisted module that
    reaches into an engine Valkey DB, in the client's OWN environment. This is the self-hosted
    counterpart the build gate can't reach."""

    def _write_module(self, root, source):
        mdir = os.path.join(root, "acme_widgets")
        os.makedirs(os.path.join(mdir, "models"))
        with open(os.path.join(mdir, "models", "thing.py"), "w") as fh:
            fh.write(source)
        return mdir

    def test_valkey_startup_blocks_raw_client_module(self):
        raw = (
            "from fullfinity.engine.valkey import get_async_valkey\n"
            "async def go():\n"
            "    return await get_async_valkey('auth_valkey').get('session:token')\n"
        )
        with tempfile.TemporaryDirectory() as root:
            mdir = self._write_module(root, raw)
            with self.assertRaises(ConfigurationError):
                gate.enforce_installed_module("acme_widgets", mdir)

    def test_valkey_startup_allows_valstore_module(self):
        clean = (
            "async def go(env):\n"
            "    return await env.valstore('acme_widgets').get('flag')\n"
        )
        with tempfile.TemporaryDirectory() as root:
            mdir = self._write_module(root, clean)
            gate.enforce_installed_module("acme_widgets", mdir)  # must NOT raise

    def test_valkey_startup_skips_allowlisted_module(self):
        raw = "from fullfinity.engine.valkey import get_async_valkey\nx = get_async_valkey('auth_valkey')\n"
        with tempfile.TemporaryDirectory() as root:
            mdir = self._write_module(root, raw)
            # 'core' is allowlisted — even raw access is permitted (engine-owned plumbing).
            gate.enforce_installed_module("core", mdir)  # must NOT raise
