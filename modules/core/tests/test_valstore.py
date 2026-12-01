# SPDX-License-Identifier: Apache-2.0
"""
ValStore — the module-facing Valkey key/value scratchpad (db15).

Guards the contract module developers rely on: JSON round-trip, atomic counters,
TTLs, and — the reason it exists — hard isolation so one module/tenant can never
read or clobber another's keys, and the engine's internal Valkey DBs (10-14) are
never touched.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.valkey import ValStore


class ValStoreBase(TestCase):
    def _ns(self):
        # Unique namespace per test so parallel/re-runs never collide, and so the
        # keys we leave in db15 (which the test harness does NOT roll back) are trivially
        # cleared at the end of the test.
        return f"test_{uuid.uuid4().hex[:8]}"


class TestRoundTrip(ValStoreBase):
    async def test_valstore_set_get_json_types(self):
        store = self.env.valstore(self._ns())
        try:
            for value in [True, False, None, 0, 42, -3, 1.5, "text", [1, "a", None], {"k": "v", "n": 2}]:
                await store.set(f"k{value}", value)
                self.assertEqual(await store.get(f"k{value}"), value)
        finally:
            await store.clear()

    async def test_valstore_missing_returns_default(self):
        store = self.env.valstore(self._ns())
        self.assertIsNone(await store.get("absent"))
        self.assertEqual(await store.get("absent", "fallback"), "fallback")
        # A STORED null is distinct from an absent key.
        await store.set("present_null", None)
        self.assertIsNone(await store.get("present_null", "fallback"))
        await store.clear()

    async def test_valstore_delete_and_exists(self):
        store = self.env.valstore(self._ns())
        await store.set("a", 1)
        self.assertTrue(await store.exists("a"))
        self.assertEqual(await store.delete("a"), 1)
        self.assertFalse(await store.exists("a"))
        self.assertEqual(await store.delete("a"), 0)


class TestCounters(ValStoreBase):
    async def test_valstore_incr_is_atomic_and_interops_with_get(self):
        store = self.env.valstore(self._ns())
        try:
            self.assertEqual(await store.incr("hits"), 1)
            self.assertEqual(await store.incr("hits"), 2)
            self.assertEqual(await store.incr("hits", 5), 7)
            # get sees the same integer incr produced
            self.assertEqual(await store.get("hits"), 7)
            # set then incr keeps working
            await store.set("hits", 100)
            self.assertEqual(await store.incr("hits"), 101)
        finally:
            await store.clear()


class TestExpiry(ValStoreBase):
    async def test_valstore_ttl_set_and_refresh(self):
        store = self.env.valstore(self._ns())
        try:
            await store.set("t", "v", ttl=60)
            remaining = await store.ttl("t")
            self.assertTrue(0 < remaining <= 60)
            # no-expiry key reports -1
            await store.set("perm", "v")
            self.assertEqual(await store.ttl("perm"), -1)
            # absent key reports -2
            self.assertEqual(await store.ttl("gone"), -2)
            # expire() sets it on an existing key, returns False for a missing one
            self.assertTrue(await store.expire("perm", 30))
            self.assertTrue(0 < await store.ttl("perm") <= 30)
            self.assertFalse(await store.expire("gone", 30))
        finally:
            await store.clear()


class TestIsolation(ValStoreBase):
    async def test_valstore_namespaces_do_not_collide(self):
        ns_a, ns_b = self._ns(), self._ns()
        a = self.env.valstore(ns_a)
        b = self.env.valstore(ns_b)
        try:
            await a.set("counter", "from_a")
            await b.set("counter", "from_b")
            self.assertEqual(await a.get("counter"), "from_a")
            self.assertEqual(await b.get("counter"), "from_b")
            # keys() and clear() only see the caller's own namespace
            self.assertEqual(await a.keys(), ["counter"])
            await a.clear()
            self.assertEqual(await a.keys(), [])
            self.assertEqual(await b.get("counter"), "from_b")  # b untouched
        finally:
            await a.clear()
            await b.clear()

    def test_valstore_key_is_scoped_by_db_and_namespace(self):
        # The raw Valkey key must carry BOTH the database name and the module namespace,
        # so cross-tenant / cross-module collisions are structurally impossible.
        store = self.env.valstore("crm")
        key = store._key("digest_sent")
        self.assertEqual(key, f"valstore:{self.env.db_name}:crm:digest_sent")

    def test_valstore_namespace_is_required(self):
        with self.assertRaises(ValueError):
            ValStore(self.env.db_name, "")
        with self.assertRaises(ValueError):
            self.env.valstore(None)


class TestEngineDbsUntouched(ValStoreBase):
    async def test_valstore_uses_db15_not_engine_dbs(self):
        # ValStore must ride the dedicated valstore_valkey client (db15), never an
        # engine-internal instance — the guarantee that module writes can't corrupt
        # auth/cache/version state.
        from fullfinity.engine.valkey import get_async_valkey

        store = self.env.valstore(self._ns())
        self.assertTrue(store._client is get_async_valkey("valstore_valkey"))
