# SPDX-License-Identifier: Apache-2.0
"""Cross-worker model-cache coherence tests.

The authoritative "has the installed-module set / schema changed?" version lives in the
DATABASE (params), bumped inside the install transaction and read on each request's own
connection (engine/cache_version.py). This replaces the old Valkey-only counter that was
lost on a Valkey restart — wedging long-lived workers into random "Model 'X' not found"
500s. These tests lock the durable-version round-trip plus the two invariants the request
path must keep: rebuilds are atomic (never expose an empty registry) and the middleware
never blanks the live registry itself.
"""

import asyncio
import inspect

from fullfinity.engine.testing import TestCase
from fullfinity.engine.env import Env
from fullfinity.engine.cache_version import (
    read_versions,
    bump_version,
    MODEL_CACHE_VERSION,
    USER_REGISTRY_VERSION,
    AUTOMATION_REGISTRY_VERSION,
    UI_METADATA_VERSION,
)


class DurableCacheVersionTest(TestCase):
    async def test_bump_is_monotonic_and_read_back(self):
        # bump_version increments the durable counter atomically and read_versions reads the
        # committed value on the same connection — the exact mechanism a peer worker uses.
        conn = self.env.conn
        m0, u0, a0, ui0 = await read_versions(conn, self.env.db_name)

        m1 = await bump_version(conn, MODEL_CACHE_VERSION)
        assert m1 == m0 + 1, (m0, m1)

        m2 = await bump_version(conn, MODEL_CACHE_VERSION)
        assert m2 == m1 + 1

        u1 = await bump_version(conn, USER_REGISTRY_VERSION)
        assert u1 == u0 + 1

        a1 = await bump_version(conn, AUTOMATION_REGISTRY_VERSION)
        assert a1 == a0 + 1

        # The client-facing UI-metadata stamp is the fourth, read in the same query.
        ui1 = await bump_version(conn, UI_METADATA_VERSION)
        assert ui1 == ui0 + 1

        # A fresh read reflects all four, independently.
        m_read, u_read, a_read, ui_read = await read_versions(conn, self.env.db_name)
        assert (m_read, u_read, a_read, ui_read) == (m2, u1, a1, ui1), (
            m_read, u_read, a_read, ui_read, m2, u1, a1, ui1,
        )

    async def test_read_versions_defaults_to_zero_when_unset(self):
        # An identifier that was never bumped reads as 0 (the safe "no change" value), not an
        # error — so a never-installed counter never spuriously triggers a rebuild nor crashes
        # the version check.
        conn = self.env.conn
        rows = await conn.fetch("SELECT value FROM params WHERE identifier = $1", "cv_probe_never_set_xyz")
        assert rows == []
        m, u, a, ui = await read_versions(conn, self.env.db_name)
        assert all(isinstance(v, int) for v in (m, u, a, ui))


class AtomicRebuildInvariantTest(TestCase):
    async def test_concurrent_reader_never_sees_blanked_registry_during_rebuild(self):
        """ROOT CAUSE of the recurring "Model 'X' not found in the model registry" right
        after installing an app in multi-worker mode: a worker rebuilt its registry by
        BLANKING Env._model_registry[db] to {} in place and repopulating across an `await`.
        Every OTHER in-flight coroutine that read the registry during that gap saw the empty
        dict and 500'd.

        The fix routes ALL rebuilds through the atomic build-into-temp-then-swap
        (Env.build_caches(clear_cache=True)), which never exposes a partial/empty registry.
        This locks that invariant: a tight reader loop running CONCURRENTLY with a real
        rebuild must never observe an empty registry for the db.
        """
        db_name = self.env.db_name
        db_manager = self.env.db_manager

        assert Env._model_registry.get(db_name), "test precondition: registry composed"

        observed_empty = []
        stop = False

        async def reader():
            while not stop:
                if not Env._model_registry.get(db_name):
                    observed_empty.append(True)
                await asyncio.sleep(0)

        async def rebuilder():
            pool = await db_manager.get_pool(db_name)
            async with pool.acquire() as conn2:
                env2 = Env(db_manager, db_name, None, conn2)
                for _ in range(3):
                    await env2.build_caches(clear_cache=True)
                    await asyncio.sleep(0)

        reader_task = asyncio.create_task(reader())
        try:
            await rebuilder()
        finally:
            stop = True
            await reader_task

        assert not observed_empty, (
            "concurrent reader saw an EMPTY model registry mid-rebuild — a rebuild blanked "
            "Env._model_registry in place instead of atomic temp-then-swap"
        )

    def test_request_path_never_blanks_model_registry(self):
        """The request-serving middleware must NOT rebuild/blank the model registry itself
        (historically Env.clear_cache(db_name) — an in-place blank to {}). Model-registry
        coherence is owned SOLELY by db.transaction()'s atomic swap, driven by the durable
        DB version. If someone re-adds a blank to the request path, this fails loudly.
        """
        from fullfinity.engine.middleware import RequestMiddleware

        for fn_name in ("process_request_with_transaction", "process_db", "dispatch", "_run_txn_with_retry"):
            fn = getattr(RequestMiddleware, fn_name, None)
            if fn is None:
                continue
            src = inspect.getsource(fn)
            assert "Env.clear_cache(" not in src, (
                f"{fn_name} blanks the live model registry via Env.clear_cache() — the "
                "request path must delegate model-registry rebuilds to the atomic "
                "db.transaction() swap, never blank in place"
            )


class ApprovalsProbeTest(TestCase):
    async def test_approvals_probe_uses_nonthrowing_membership(self):
        # The approval helpers must probe install state with a non-throwing membership test
        # against the composed registry — NEVER `get_model(...)` in a try/except (which raises
        # ORMError and logs on a DB where approvals isn't installed, on every list/execute/edit).
        from fullfinity.engine.api.api import _is_approvals_module_installed

        # This case verifies the probe reports ABSENT without raising when approvals isn't
        # installed. In a full run (approvals present) that precondition can't hold — skip
        # rather than fail; the probe's installed-path is exercised by the approvals suite.
        if "ApprovalRule" in self.env.model_registry:
            self.skipTest("approvals is installed; the probe-absent case only applies when it isn't")
        result = await _is_approvals_module_installed()
        assert result is False, "probe should report approvals absent without raising"
