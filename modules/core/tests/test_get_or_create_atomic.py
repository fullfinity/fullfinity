# SPDX-License-Identifier: Apache-2.0
"""`get_or_create` must return ONE record to concurrent callers, with no unique constraint.

Its docstring promised for years that it "handles race conditions", but the only defence was
catching UniqueViolationError — which never fires unless the lookup fields carry a unique
constraint. Almost no model has one, so on ~60 call sites it was a plain check-then-act:
both callers looked, neither found, both created.

That is how one shopper ended up with two ecommerce carts 120ms apart — the older orphaned
at zero, holding a document number of its own.

Contact is the model under test precisely BECAUSE it has no unique constraint on these
fields: with one, the old code would have passed and proved nothing.

Run: ./fullfinity-server -c config.yaml test --module core -k GetOrCreateAtomic
"""

import asyncio

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class GetOrCreateAtomicTest(TestCase):
    async def _in_own_transaction(self, fn):
        """Run `fn()` on its own connection + transaction, the way a separate request does."""
        from fullfinity.engine.env import Env
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.base import elevate

        db_manager = self.env.db_manager
        pool = await db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as conn:
            async with conn.transaction():
                env = Env(db_manager=db_manager, db_name=self.env.db_name, conn=conn)
                token = env_ctx.set(env)
                try:
                    with elevate():
                        result = await fn()
                        # Writes are lazy; the framework's transaction wrapper flushes at
                        # commit and a raw asyncpg transaction does not.
                        await get_model("Contact").flush()
                        return result
                finally:
                    env_ctx.reset(token)

    async def test_concurrent_callers_get_one_record(self):
        email = "race.probe@test.fullfinity"

        async def _get_or_create():
            contact, created = await get_model("Contact").get_or_create(
                email=email, entity_type="Person", defaults={"name": "Race Probe"}
            )
            return contact.id, created

        async def _count():
            return await get_model("Contact").filter(email=email).count()

        async def _cleanup():
            await get_model("Contact").filter(email=email).delete()

        try:
            results = await asyncio.gather(
                *[self._in_own_transaction(_get_or_create) for _ in range(8)]
            )
            ids = {rid for rid, _ in results}
            created_count = sum(1 for _, created in results if created)
            rows = await self._in_own_transaction(_count)
        finally:
            await self._in_own_transaction(_cleanup)

        self.assertEqual(rows, 1, f"{rows} contacts exist — get_or_create created duplicates")
        self.assertEqual(len(ids), 1, f"callers got different records: {ids}")
        self.assertEqual(created_count, 1, "more than one caller believed it created the record")

    async def test_the_return_type_does_not_depend_on_who_won(self):
        """The create branch returned a RecordList, the lookup branch a single record — so
        `result[0]` worked only for whichever caller happened to create the row."""
        email = "race.probe.type@test.fullfinity"
        Contact = get_model("Contact")
        try:
            first, created_first = await Contact.get_or_create(
                email=email, entity_type="Person", defaults={"name": "Type Probe"}
            )
            second, created_second = await Contact.get_or_create(
                email=email, entity_type="Person", defaults={"name": "Type Probe"}
            )
            self.assertTrue(created_first)
            self.assertFalse(created_second)
            self.assertEqual(type(first), type(second))
            self.assertEqual(first.id, second.id)
        finally:
            await Contact.filter(email=email).delete()
