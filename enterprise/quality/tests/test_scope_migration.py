# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixture for the `QualityControlPoint.product` complex ledger entry.

A control point used to scope to exactly one Product and one Product Category — two
single pickers that had to agree, and no way to name a second product. They became
multi-select lists. `carry_scope_to_multiselect` moves an existing DB's single picks into
the new junctions and drops the legacy columns.

Run with:
    ./fullfinity-server -c config.yaml test --module quality -k ScopeMigration
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.quality.migrations import carry_scope_to_multiselect


class TestScopeMigration(TestCase):
    async def test_single_picks_are_carried_into_the_lists(self):
        QualityControlPoint = get_model("QualityControlPoint")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")

        category = await ProductCategory.create(name="Migration Category")
        product = await Product.create(name="Migration Product")
        point = await QualityControlPoint.create(
            name="Legacy scoped point", check_type="Pass-Fail", frequency="Every"
        )

        table = QualityControlPoint._table_name
        conn = self.env.conn

        # Rebuild the pre-migration shape: the two legacy single-pick columns, populated.
        await self.execute_ddl(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS product_id INTEGER")
        await self.execute_ddl(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS product_category_id INTEGER"
        )
        await conn.execute(
            f"UPDATE {table} SET product_id = $1, product_category_id = $2 WHERE id = $3",
            product.id, category.id, point.id,
        )

        await carry_scope_to_multiselect(self.env)

        moved = await QualityControlPoint.filter(id=point.id).prefetch_related(
            "products", "product_categories"
        ).first()
        self.assertEqual([p.id for p in moved.products], [product.id])
        self.assertEqual([c.id for c in moved.product_categories], [category.id])

        # The legacy columns are gone, so a replay cannot re-import stale scope.
        for column in ("product_id", "product_category_id"):
            row = await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = $1 AND column_name = $2",
                table, column,
            )
            self.assertIsNone(row, f"{column} should have been dropped")

    async def test_no_op_without_the_legacy_columns(self):
        """A fresh install (or a second replay) has nothing to carry and must not raise."""
        QualityControlPoint = get_model("QualityControlPoint")
        Product = get_model("Product")

        product = await Product.create(name="Current Scope Product")
        point = await QualityControlPoint.create(
            name="Current scoped point",
            check_type="Pass-Fail",
            frequency="Every",
            products=[["link", [product.id]]],
        )

        await carry_scope_to_multiselect(self.env)
        await carry_scope_to_multiselect(self.env)

        kept = await QualityControlPoint.filter(id=point.id).prefetch_related("products").first()
        self.assertEqual([p.id for p in kept.products], [product.id])
