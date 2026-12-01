# SPDX-License-Identifier: Apache-2.0
"""A number is zero when nobody gave it a value — unless it is declared `nullable=True`.

Two halves that must agree: the field (what a record reads and writes) and the column
(what the database holds). A column that still allowed NULL under a field that reads 0
is how a thousand `or 0` guards came to exist — raw SQL, aggregates and reports saw the
third state the ORM was hiding.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k number_blank
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.fields import Float, Integer, Monetary
from fullfinity.engine.testing import TestCase


class NumberFieldTest(TestCase):
    async def _reload(self, record_id):
        model = get_model("OrmScalar")
        await model.flush()
        return await model.filter(id=record_id).first()

    async def test_an_unset_number_is_zero_and_a_nullable_one_is_blank(self):
        record = (await get_model("OrmScalar").create(name="Unset"))[0]
        fresh = await self._reload(record.id)
        self.assertEqual((fresh.count, fresh.ratio, fresh.price), (0, 0.0, 0.0))
        self.assertEqual((fresh.reading, fresh.cap, fresh.allowance), (None, None, None))

    async def test_clearing_a_number_stores_zero_and_clearing_a_nullable_one_stores_blank(self):
        record = (
            await get_model("OrmScalar").create(name="Cleared", count=3, reading=2.5, cap=4, allowance=9.0)
        )[0]
        await record.update(count=None, reading=None, cap=None, allowance=None)
        fresh = await self._reload(record.id)
        self.assertEqual(fresh.count, 0)
        self.assertEqual((fresh.reading, fresh.cap, fresh.allowance), (None, None, None))

    async def test_a_nullable_zero_is_zero_not_blank(self):
        record = (await get_model("OrmScalar").create(name="Zero", reading=0.0, cap=0))[0]
        fresh = await self._reload(record.id)
        self.assertEqual((fresh.reading, fresh.cap), (0.0, 0))

    def test_default_none_is_refused_with_the_spelling_to_use(self):
        for kind in (Integer, Float, Monetary):
            with self.assertRaises(ORMError) as raised:
                kind(default=None)
            self.assertIn("nullable=True", str(raised.exception))

    def test_a_required_number_gets_no_implicit_zero(self):
        # "Required" means somebody answers; a zero filled in for them would pass the check.
        self.assertIsNone(Integer(required=True).default)
        self.assertEqual(Integer().default, 0)
        self.assertEqual(Float().default, 0.0)
        self.assertIsNone(Float(nullable=True).default)
        self.assertEqual(Float(nullable=True, default=1.5).default, 1.5)


class NumberColumnTest(TestCase):
    """The schema step that brings a live column into line with its declaration."""

    async def _column(self, name):
        env = env_ctx.get()
        return await env.conn.fetchrow(
            """
            SELECT is_nullable, column_default FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'ormscalar' AND column_name = $1
            """,
            name,
        )

    def _registry(self, **fields):
        return {"OrmScalar": {"_table_name": "ormscalar", "fields": fields}}

    async def test_a_number_column_is_not_null_with_a_zero_default(self):
        count = await self._column("count")
        self.assertEqual(count["is_nullable"], "NO")
        self.assertIsNotNone(count["column_default"])
        self.assertEqual((await self._column("reading"))["is_nullable"], "YES")

    async def test_an_old_nullable_column_is_backfilled_and_constrained(self):
        env = env_ctx.get()
        record = (await get_model("OrmScalar").create(name="Legacy"))[0]
        await get_model("OrmScalar").flush()
        await self.execute_ddl(
            "ALTER TABLE ormscalar ALTER COLUMN count DROP DEFAULT, ALTER COLUMN count DROP NOT NULL"
        )
        await env.conn.execute("UPDATE ormscalar SET count = NULL WHERE id = $1", record.id)

        registry = self._registry(count={"type": "Integer", "store": True, "default": 0})
        await env.db_manager._converge_not_null_by_value(env, registry)

        self.assertEqual(await env.conn.fetchval("SELECT count FROM ormscalar WHERE id = $1", record.id), 0)
        column = await self._column("count")
        self.assertEqual(column["is_nullable"], "NO")
        self.assertIsNotNone(column["column_default"])
        # A raw INSERT that omits it gets the declared default from the database.
        new_id = await env.conn.fetchval("INSERT INTO ormscalar (name) VALUES ('raw') RETURNING id")
        self.assertEqual(await env.conn.fetchval("SELECT count FROM ormscalar WHERE id = $1", new_id), 0)

    async def test_a_changed_default_reaches_the_column(self):
        env = env_ctx.get()
        registry = self._registry(count={"type": "Integer", "store": True, "default": 7})
        await env.db_manager._converge_not_null_by_value(env, registry)
        new_id = await env.conn.fetchval("INSERT INTO ormscalar (name) VALUES ('raw') RETURNING id")
        self.assertEqual(await env.conn.fetchval("SELECT count FROM ormscalar WHERE id = $1", new_id), 7)

    async def test_a_number_declared_nullable_later_has_its_constraint_dropped(self):
        env = env_ctx.get()
        await self.execute_ddl(
            "ALTER TABLE ormscalar ALTER COLUMN reading SET DEFAULT 0, "
            "ALTER COLUMN reading SET NOT NULL"
        )
        registry = self._registry(reading={"type": "Float", "store": True, "nullable": True})
        await env.db_manager._converge_not_null_by_value(env, registry)
        column = await self._column("reading")
        self.assertEqual(column["is_nullable"], "YES")
        self.assertIsNone(column["column_default"])

    async def test_convergence_is_idempotent(self):
        env = env_ctx.get()
        registry = self._registry(
            count={"type": "Integer", "store": True, "default": 0},
            reading={"type": "Float", "store": True, "nullable": True},
        )
        await env.db_manager._converge_not_null_by_value(env, registry)
        await env.db_manager._converge_not_null_by_value(env, registry)
