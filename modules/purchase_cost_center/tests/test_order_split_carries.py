# SPDX-License-Identifier: Apache-2.0
"""A purchase order line's dimension split is decided on the order and carried onto the bill
lines raised from it, where it counts once the bill is posted.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_cost_center
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class OrderSplitCarriesTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        sfx = uuid.uuid4().hex[:6]
        cls.vendor = await get_model("Contact").create(name=f"Dimension Vendor {sfx}", is_vendor=True)
        product = await get_model("Product").create(name=f"Dimension Part {sfx}", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()
        dimension = await get_model("Dimension").create(name=f"Projects {sfx}")
        cls.project_value = await get_model("DimensionValue").create(name="Apex", dimension=dimension.id)

    async def test_the_bill_line_takes_the_order_lines_split(self):
        PurchaseOrder = get_model("PurchaseOrder")
        order = await PurchaseOrder.create(vendor=self.vendor.id, date=date.today())
        line = await get_model("PurchaseOrderLine").create(
            order=order.id, display_type="Product", description="Part",
            product_variant=self.variant.id, quantity=3, unit_price=20.0,
        )
        DimensionSplit = get_model("DimensionSplit")
        await DimensionSplit.create(purchase_line=line.id, dimension_value=self.project_value.id, percent=100.0)
        await order.action_confirm()

        wizard = await get_model("CreateBillWizard").new({"order": order.id, "bill_date": date.today()})
        await wizard.action_create_bill()

        line = await get_model("PurchaseOrderLine").filter(id=line.id).prefetch_related("bill_lines").first()
        self.assertEqual(len(line.bill_lines), 1)
        carried = await DimensionSplit.filter(Q(document_line=line.bill_lines[0].id)).all()
        self.assertEqual([(s.dimension_value_id, s.percent) for s in carried], [(self.project_value.id, 100.0)])

    async def test_a_bill_line_created_already_linked_carries_the_split_too(self):
        order = await get_model("PurchaseOrder").create(vendor=self.vendor.id, date=date.today())
        line = await get_model("PurchaseOrderLine").create(
            order=order.id, display_type="Product", description="Part",
            product_variant=self.variant.id, quantity=3, unit_price=20.0,
        )
        DimensionSplit = get_model("DimensionSplit")
        await DimensionSplit.create(purchase_line=line.id, dimension_value=self.project_value.id, percent=100.0)
        await order.action_confirm()
        wizard = await get_model("CreateBillWizard").new({"order": order.id, "bill_date": date.today()})
        await wizard.action_create_bill()
        line = await get_model("PurchaseOrderLine").filter(id=line.id).prefetch_related("bill_lines").first()

        extra = await get_model("FinancialDocumentLine").create(
            financial_document=line.bill_lines[0].financial_document_id,
            product=self.variant.id, description="Part", quantity=1, unit_price=20.0,
            purchase_lines=[["link", [line.id]]],
        )

        carried = await DimensionSplit.filter(Q(document_line=extra.id)).all()
        self.assertEqual([(s.dimension_value_id, s.percent) for s in carried],
                         [(self.project_value.id, 100.0)])
