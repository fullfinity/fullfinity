# SPDX-License-Identifier: Apache-2.0
"""An invoice billed from an order reports the margin that was quoted, and an order's cost
and margin are seen only by the Costs & Margins group.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_invoice_carries_order_margin
"""

import uuid

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.exceptions import AccessError
from fullfinity.engine.testing import TestCase


class InvoiceCarriesOrderMarginTest(TestCase):

    async def setUp(self):
        await super().setUp()
        tag = uuid.uuid4().hex[:6]
        company = await get_user_company(None)
        await company.fetch_related("currency")
        product = (await get_model("Product").create(
            name=f"Quoted Widget {tag}", sale_price=40.0, cost_price=25.0,
            track_inventory=False, currency=company.currency.id,
        ))[0]
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        self.product = product
        customer = (await get_model("Contact").create(name=f"Quoted Customer {tag}", is_customer=True))[0]
        pricelist = (await get_model("Pricelist").create(
            name=f"Quoted Pricelist {tag}", currency=company.currency.id,
        ))[0]
        order = (await get_model("SaleOrder").create(
            contact=customer.id, pricelist=pricelist.id,
        ))[0]
        line = (await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", product_variant=self.variant.id,
            quantity=3, unit_price=40.0,
        ))[0]
        await order.action_confirm()
        self.order = await get_model("SaleOrder").filter(id=order.id).first()
        self.order_line = await get_model("SaleOrderLine").filter(id=line.id).first()

    async def _invoice(self):
        wizard = await get_model("CreateInvoiceWizard").new(
            {"order": self.order.id, "invoice_type": "Regular"}
        )
        await wizard.action_create_invoice()
        return await get_model("FinancialDocumentLine").filter(
            sale_lines__id=self.order_line.id
        ).prefetch_related("financial_document").first()

    async def test_the_invoice_line_carries_the_order_lines_cost(self):
        # The catalogue cost moving afterwards must not change what was quoted.
        await self.product.update(cost_price=90.0)
        line = await self._invoice()
        self.assertIsNotNone(line)
        self.assertEqual(line.cost, 25.0)
        self.assertEqual(line.margin, self.order_line.margin)
        invoice = await get_model("FinancialDocument").filter(id=line.financial_document.id).first()
        self.assertEqual(invoice.total_cost, 75.0)
        self.assertEqual(invoice.margin, 45.0)

    async def test_an_order_lines_cost_is_withheld_from_a_salesperson(self):
        from fullfinity.engine.api.api import fetch_model_data

        flt = f"Q(id={self.order_line.id})"
        fields = ["id", "unit_price", "cost", "margin"]
        async with self.act_as_role("sales_user_group"):
            rows, _ = await fetch_model_data("SaleOrderLine", filter_str=flt, fields=fields)
            for row in rows:
                self.assertNotIn("cost", row)
                self.assertNotIn("margin", row)
            order_rows, _ = await fetch_model_data(
                "SaleOrder", filter_str=f"Q(id={self.order.id})", fields=["id", "total_cost", "margin"]
            )
            for row in order_rows:
                self.assertNotIn("total_cost", row)
                self.assertNotIn("margin", row)
            with self.assertRaises(AccessError):
                await fetch_model_data("SaleOrderLine", filter_str="Q(cost__lt=1)", counter=True)
            # Lowering the cost is how a salesperson would raise their own margin.
            from fullfinity.engine.utils import assert_can_write_fields
            with self.assertRaises(AccessError):
                assert_can_write_fields(get_model("SaleOrderLine"), {"cost": 1.0})

        async with self.act_as_role("sales_manager_group"):
            rows, _ = await fetch_model_data("SaleOrderLine", filter_str=flt, fields=fields)
            self.assertEqual([row["cost"] for row in rows], [25.0])
