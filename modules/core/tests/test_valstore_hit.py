# SPDX-License-Identifier: Apache-2.0
"""`ValStore.hit` — the one rate limiter.

A dozen modules counted with `incr` and set the expiry only on the first hit, in a second round
trip; a process that stopped in between left a counter with no expiry, and whatever it counted
was refused for good. `hit` re-applies the expiry whenever the key has none.

Run: ./fullfinity-server -c config.yaml test --module core -k valstore_hit
"""
import uuid

from fullfinity.engine.testing import TestCase


class TestValStoreHit(TestCase):
    async def test_refuses_only_past_the_limit(self):
        store = self.env.valstore("core_test")
        key = f"hit:{uuid.uuid4().hex}"
        self.assertEqual([await store.hit(key, 2, 60) for _ in range(3)], [False, False, True])
        self.assertGreater(await store.ttl(key), 0)

    async def test_a_counter_left_without_expiry_regains_one(self):
        store = self.env.valstore("core_test")
        key = f"hit:{uuid.uuid4().hex}"
        await store.incr(key)  # what an interrupted incr-then-expire left behind
        self.assertEqual(await store.ttl(key), -1)
        await store.hit(key, 5, 60)
        self.assertGreater(await store.ttl(key), 0, "the counter would never expire")
        await store.delete(key)
