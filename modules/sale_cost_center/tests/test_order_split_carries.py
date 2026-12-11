# SPDX-License-Identifier: Apache-2.0
"""A sales order line's dimension split is decided on the order and carried onto the invoice
lines raised from it, where it counts once the invoice is posted.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_cost_center
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class OrderSplitCarriesTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        sfx = uuid.uuid4().hex[:6]
        cls.contact = await get_model("Contact").create(name=f"Dimension Customer {sfx}")
        product = await get_model("Product").create(name=f"Dimension Widget {sfx}", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()
        dimension = await get_model("Dimension").create(name=f"Departments {sfx}")
        cls.sales_value = await get_model("DimensionValue").create(name="Sales", dimension=dimension.id)
        cls.support_value = await get_model("DimensionValue").create(name="Support", dimension=dimension.id)

    async def test_the_invoice_line_takes_the_order_lines_split(self):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=self.contact.id, invoice_policy="Ordered Quantities")
        line = await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Widget",
            product_variant=self.variant.id, quantity=2, unit_price=50.0,
        )
        DimensionSplit = get_model("DimensionSplit")
        await DimensionSplit.create([
            {"sale_line": line.id, "dimension_value": self.sales_value.id, "percent": 60.0},
            {"sale_line": line.id, "dimension_value": self.support_value.id, "percent": 40.0},
        ])
        await order.action_confirm()

        wizard = await get_model("CreateInvoiceWizard").new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()

        line = await get_model("SaleOrderLine").filter(id=line.id).prefetch_related("invoice_lines").first()
        self.assertEqual(len(line.invoice_lines), 1)
        carried = await DimensionSplit.filter(Q(document_line=line.invoice_lines[0].id)).all()
        self.assertEqual(
            sorted((s.dimension_value_id, s.percent) for s in carried),
            sorted([(self.sales_value.id, 60.0), (self.support_value.id, 40.0)]),
        )

    async def test_a_link_made_from_the_order_line_carries_the_split_too(self):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=self.contact.id, invoice_policy="Ordered Quantities")
        line = await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Widget",
            product_variant=self.variant.id, quantity=2, unit_price=50.0,
        )
        DimensionSplit = get_model("DimensionSplit")
        await DimensionSplit.create(sale_line=line.id, dimension_value=self.sales_value.id, percent=100.0)
        await order.action_confirm()
        wizard = await get_model("CreateInvoiceWizard").new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        line = await get_model("SaleOrderLine").filter(id=line.id).prefetch_related("invoice_lines").first()

        extra = await get_model("FinancialDocumentLine").create(
            financial_document=line.invoice_lines[0].financial_document_id,
            product=self.variant.id, description="Widget", quantity=1, unit_price=50.0,
        )
        await line.update(invoice_lines=[["link", [extra.id]]])

        carried = await DimensionSplit.filter(Q(document_line=extra.id)).all()
        self.assertEqual([(s.dimension_value_id, s.percent) for s in carried],
                         [(self.sales_value.id, 100.0)])
