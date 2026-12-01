# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for product `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by example,
so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier

from fullfinity.modules.product.migrations import (
    backfill_line_create_variant,
    drop_legacy_variant_combination_constraint,
)


class BackfillLineCreateVariantTest(TestCase):
    """`data` id=2: carry each attribute line's create_variant down from its attribute.

    The mode moved from `ProductAttribute` (renamed to `default_create_variant`) onto the
    per-product `ProductTemplateAttributeLine`. On upgrade the additive column defaults to
    "Always"; the hook must overwrite that with the attribute's default so a Dynamic/Never
    attribute's existing lines keep their mode.
    """

    async def test_backfill_carries_mode_from_attribute(self):
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        # A Never attribute + a product line using it. The line inherits "Never" on create.
        attr = await ProductAttribute.create(name="Replay Lid", default_create_variant="Never")
        val = await ProductAttributeValue.create(attribute=attr, name="Standard")
        product = await Product.create(name="Replay Bottle", has_variants=True)
        line = await Line.create(product=product, attribute=attr, value_ids=[["link", val.id]])
        self.assertEqual(line.create_variant, "Never")

        # Simulate the pre-migration artifact: force the additive column default onto the
        # row, exactly as an upgraded DB's ADD COLUMN would have left it.
        conn = self.env.conn
        tbl = quote_identifier(Line._table_name)
        await conn.execute(f"UPDATE {tbl} SET create_variant = 'Always' WHERE id = $1", line.id)

        await backfill_line_create_variant(self.env)

        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.create_variant, "Never", "backfill should restore the attribute's mode")

        # Idempotent second run — value stays correct.
        await backfill_line_create_variant(self.env)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.create_variant, "Never")


class DropLegacyCombinationConstraintTest(TestCase):
    """`data` id=3: drop the short-lived UNIQUE (product, combination_signature) constraint that
    an earlier iteration created, recovering DBs that still carry it."""

    async def test_drops_constraint_if_present(self):
        conn = self.env.conn
        cname = "productvariant_product_combination_signature_uniq"

        # Simulate a DB that already carries the legacy constraint. Build it as a UNIQUE INDEX
        # over a fresh helper column so it exists to be dropped without depending on the live
        # (intentionally non-unique) combination data being duplicate-free.
        await self.execute_ddl(f"ALTER TABLE productvariant DROP CONSTRAINT IF EXISTS {cname}")
        await self.execute_ddl("ALTER TABLE productvariant ADD COLUMN IF NOT EXISTS _uniq_probe int")
        await self.execute_ddl(
            f"ALTER TABLE productvariant ADD CONSTRAINT {cname} UNIQUE (product_id, _uniq_probe)"
        )
        self.assertEqual(
            await conn.fetchval("SELECT count(*) FROM pg_constraint WHERE conname = $1", cname), 1
        )

        await drop_legacy_variant_combination_constraint(self.env)
        self.assertEqual(
            await conn.fetchval("SELECT count(*) FROM pg_constraint WHERE conname = $1", cname), 0
        )
        await self.execute_ddl("ALTER TABLE productvariant DROP COLUMN IF EXISTS _uniq_probe")

        # Idempotent — a second run on a DB without the constraint is a no-op.
        await drop_legacy_variant_combination_constraint(self.env)
