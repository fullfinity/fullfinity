# SPDX-License-Identifier: Apache-2.0
"""A stored mirror must hold its value from the moment the record is created.

`FinancialDocumentLine.product_category` mirrors `product__product__category` and owns a
real column, so it is what reports group and filter by. Created with a product whose
category is set, the column came back NULL — the mirror was never resolved.

Found by the write-coherence sweep, which compares a stored mirror against walking its own
path rather than against the row. That distinction is the point: a mirror that is never
filled is NULL in memory AND in the row, so the two agree perfectly and any check built on
"memory matches the database" reports success while the reporting column is empty.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_stored_mirror_filled
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestStoredMirrorFilledOnCreate(TestCase):
    async def _line_with_categorised_product(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Contact = get_model("Contact")

        category = await ProductCategory.filter().first()
        if category is None:
            category = (await ProductCategory.create(name="Mirror Category"))[0]

        product = (await Product.create(name="Mirror Fill Product", category=category.id))[0]
        variant = await ProductVariant.filter(product=product.id).first()

        contact = (await Contact.create(name="Mirror Fill Customer", is_customer=True))[0]
        Journal = get_model("Journal")
        journal = await Journal.filter().first()
        document = (await FinancialDocument.create(
            contact=contact.id, journal=journal.id, type="Customer Invoice"
        ))[0]

        line = await FinancialDocumentLine.create(
            financial_document=document.id, product=variant.id, quantity=1, unit_price=10, description="Mirror Line"
        )
        line = line[0] if not hasattr(line, "id") else line
        return line, category

    async def test_the_mirror_is_populated_on_the_record(self):
        line, category = await self._line_with_categorised_product()
        self.assertEqual(
            line.product_category_id, category.id,
            "the line was created with a categorised product but its mirrored category is empty",
        )

    async def test_the_mirror_is_populated_in_the_row(self):
        """The column is what reporting reads — an empty one is a silently wrong pivot."""
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        line, category = await self._line_with_categorised_product()
        await FinancialDocumentLine.flush()

        row = await env_ctx.get().conn.fetchrow(
            f'SELECT product_category_id FROM "{FinancialDocumentLine._table_name}" '
            f"WHERE id = $1",
            line.id,
        )
        self.assertEqual(row["product_category_id"], category.id)
