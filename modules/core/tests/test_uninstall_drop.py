# SPDX-License-Identifier: Apache-2.0
"""Uninstall drops the schema a module brought in — and ONLY that.

An explicit module uninstall must remove the module's OWN tables and the columns it added to
OTHER modules' tables (its `__inherit__` contributions) — not leak them (the additive-only
migration diff never drops, but an explicit uninstall is a different, intentional action).

The subtle part is inbound foreign keys. For every table that holds an FK into an owned table,
the whole-table-vs-column choice is made from POST-migration registry survival:
  * a referring table that's GONE from the registry is an orphaned derived table (e.g. an
    auto-generated followers junction whose model was removed) → drop it whole;
  * a referring table that SURVIVES keeps its table and data — we strip only the FK column.
    This is what protects a custom through table another module still owns (and that may carry
    yet more modules' fields) from being wrongly dropped just because we linked to it.

This drives the capture+drop directly against controlled metadata (the test runs inside a
transaction, exercising the SAVEPOINT path). Registry rows stand in for post-migration survival:
a referring table WITH a modelregistry row survives; one WITHOUT is treated as removed.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class UninstallDropTest(TestCase):
    async def test_uninstall_drops_owned_contributed_orphan_and_strips_survivor_fks(self):
        conn = self.env.conn
        Module = get_model("Module")
        ModelRegistry = get_model("ModelRegistry")
        Field = get_model("Field")

        # The fake module's OWN table, and a scalar column it contributed to contact (core).
        await self.execute_ddl("CREATE TABLE IF NOT EXISTS uninst_owned_tbl (id serial primary key)")
        await self.execute_ddl("ALTER TABLE contact ADD COLUMN IF NOT EXISTS uninst_extra_col integer")

        # A SURVIVING plain table with an inbound FK into the owned table but NO attributed field
        # (an auto-materialized reverse M2O). Its FK column must be stripped, its table kept.
        await self.execute_ddl("CREATE TABLE IF NOT EXISTS uninst_survivor (id serial primary key)")
        await self.execute_ddl(
            "ALTER TABLE uninst_survivor ADD COLUMN IF NOT EXISTS owned_id integer "
            "REFERENCES uninst_owned_tbl(id)"
        )
        # A SURVIVING custom through table another module owns, carrying ANOTHER module's field
        # (`keep_col`) plus an FK we added. Only our FK column may go; the table and keep_col stay.
        await self.execute_ddl(
            "CREATE TABLE IF NOT EXISTS uninst_custom_through "
            "(id serial primary key, keep_col text, owned_id integer REFERENCES uninst_owned_tbl(id))"
        )
        # An ORPHANED junction: a physical table with an FK into the owned table but NO surviving
        # registry row (its model was removed by the migration) → must be dropped whole.
        await self.execute_ddl(
            "CREATE TABLE IF NOT EXISTS uninst_orphan_junction "
            "(id serial primary key, owned_id integer REFERENCES uninst_owned_tbl(id))"
        )

        # The drop methods only read self.identifier — no need to persist a full Module.
        mod = await Module.filter().first()
        mod.identifier = "uninst_test"

        # Metadata: owned model + a field on Contact (attributed to us). The two SURVIVORS get
        # registry rows (attributed to another module); the orphan junction deliberately gets NONE.
        await ModelRegistry.create(
            name="UninstOwned", model="UninstOwned", identifier="UninstOwned",
            module="uninst_test", table_name="uninst_owned_tbl", is_transient=False,
        )
        await ModelRegistry.create(
            name="UninstSurvivor", model="UninstSurvivor", identifier="UninstSurvivor",
            module="other_mod", table_name="uninst_survivor", is_transient=False,
        )
        await ModelRegistry.create(
            name="UninstCustomThrough", model="UninstCustomThrough", identifier="UninstCustomThrough",
            module="other_mod", table_name="uninst_custom_through", is_transient=False, is_through_table=True,
        )
        contact_mr = await ModelRegistry.filter(model="Contact").first()
        assert contact_mr and contact_mr.module != "uninst_test", "precondition: Contact owned elsewhere"
        await Field.create(
            name="uninst_extra_col", model=contact_mr.id, module="uninst_test", type="Integer", store=True
        )

        owned, contributed, inbound = await mod._compute_module_schema_to_drop()
        assert "uninst_owned_tbl" in owned, "owned table not captured"
        assert ("contact", "uninst_extra_col") in contributed, "contributed column not captured"
        inbound_tables = {t for t, _ in inbound}
        assert {"uninst_survivor", "uninst_custom_through", "uninst_orphan_junction"} <= inbound_tables, (
            "inbound FK referrers not captured"
        )

        await mod._drop_module_schema(owned, contributed, inbound)

        async def tbl_exists(t):
            return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{t}")

        async def col_exists(t, c):
            return await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name=$2", t, c
            ) is not None

        # Owned table + orphaned junction dropped wholesale.
        assert not await tbl_exists("uninst_owned_tbl"), "owned table not dropped"
        assert not await tbl_exists("uninst_orphan_junction"), "orphan junction not dropped"
        # Survivors keep their tables; only the FK column we added is stripped.
        assert await tbl_exists("uninst_survivor"), "survivor wrongly dropped"
        assert not await col_exists("uninst_survivor", "owned_id"), "survivor FK column not stripped"
        assert await tbl_exists("uninst_custom_through"), "custom through table wrongly dropped"
        assert not await col_exists("uninst_custom_through", "owned_id"), "through FK column not stripped"
        assert await col_exists("uninst_custom_through", "keep_col"), "another module's field wrongly dropped"
        # Contact survives; our contributed scalar column is gone.
        assert await tbl_exists("contact"), "parent table wrongly dropped"
        assert not await col_exists("contact", "uninst_extra_col"), "contributed column not dropped"
