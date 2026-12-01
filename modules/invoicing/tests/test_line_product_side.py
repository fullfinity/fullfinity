# SPDX-License-Identifier: Apache-2.0
"""An invoice line offers only what its document's side may trade in.

A customer invoice or credit note offers sellable products; a vendor bill or debit note
offers purchasable ones. The line's product filter cannot branch on the document's type, so
it reads two flags off the parent (`is_sale_document` / `is_purchase_document`) inside
`__in=[True, <flag>]` clauses. The picker and the product catalog both resolve that filter in
the browser and send the resolved string here — so this pins the flags, and what the server
returns for the string each side resolves to.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k line_product_side
"""

import uuid

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase


def _resolved(filter_string, is_sale, is_purchase):
    """What the browser's processFilter makes of the filter for one document: a parent
    Boolean is written as its JS literal."""
    return filter_string.replace("_parent.is_sale_document", "true" if is_sale else "false").replace(
        "_parent.is_purchase_document", "true" if is_purchase else "false"
    )


class LineProductSideTest(TestCase):
    async def setUp(self):
        await super().setUp()
        unique = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        self.unique = unique

        async def variant(name, sale, purchase):
            product = await Product.create(
                name=f"{name} {unique}", default_code=f"{name[:3]}{unique}",
                sale_allowed=sale, purchase_allowed=purchase, track_inventory=False,
            )
            return await product.sole_variant()

        self.sold_only = await variant("SoldOnly", True, False)
        self.bought_only = await variant("BoughtOnly", False, True)
        self.both = await variant("Both", True, True)

    async def test_the_document_knows_its_side(self):
        Document = get_model("FinancialDocument")
        for doc_type, sale, purchase in (
            ("Customer Invoice", True, False),
            ("Credit Note", True, False),
            ("Vendor Bill", False, True),
            ("Debit Note", False, True),
        ):
            doc = await Document.new({"type": doc_type, "lines": []})
            self.assertEqual(doc.is_sale_document, sale, doc_type)
            self.assertEqual(doc.is_purchase_document, purchase, doc_type)

    async def _offered(self, is_sale, is_purchase):
        registry = env_ctx.get().model_registry["FinancialDocumentLine"]["fields"]
        resolved = _resolved(registry["product"]["filter"], is_sale, is_purchase)
        ours = [self.sold_only.id, self.bought_only.id, self.both.id]
        found = await get_model("ProductVariant").filter(
            eval_q(resolved, {}), id__in=ours
        ).all()
        return {v.id for v in found}

    async def test_a_sale_document_offers_sellable_products(self):
        self.assertEqual(await self._offered(True, False), {self.sold_only.id, self.both.id})

    async def test_a_purchase_document_offers_purchasable_products(self):
        self.assertEqual(await self._offered(False, True), {self.bought_only.id, self.both.id})
