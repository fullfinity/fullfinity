# SPDX-License-Identifier: Apache-2.0
"""Internal purchase requisitions convert to purchase order(s) via the conversion wizard.

The requisition carries no vendor — on conversion, RequisitionOrderWizard resolves each
line's supplier from the product supplier list (ProductVendor) and groups lines into one
PO per vendor. The approval step itself is delegated to the generic approvals module, so
it isn't tested here.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestPurchaseRequisition(TestCase):
    async def _product(self, name):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name=name, track_inventory=False)
        variant = await ProductVariant.filter(product=product.id).first()
        return product, variant

    async def _vendor(self, name):
        return await get_model("Contact").create(name=name, is_vendor=True)

    async def _supplier_price(self, vendor, product, price):
        return await get_model("ProductVendor").create(vendor=vendor, product=product, price=price)

    async def _requisition(self, ref, items):
        """items: list of (variant, qty)."""
        PurchaseRequisition = get_model("PurchaseRequisition")
        PurchaseRequisitionLine = get_model("PurchaseRequisitionLine")
        req = await PurchaseRequisition.create(name=ref)
        for variant, qty in items:
            await PurchaseRequisitionLine.create(requisition=req, product_variant=variant, quantity=qty)
        return req

    async def _wizard_for(self, req):
        Wiz = get_model("RequisitionOrderWizard")
        return await Wiz.new({"requisition": req.id}, ctx={"active_id": req.id})

    async def test_action_create_order_opens_wizard(self):
        """The requisition's convert action opens the conversion wizard (not a PO directly)."""
        _, variant = await self._product("Req Widget")
        req = await self._requisition("REQ-W", [(variant, 5)])
        action = await req.action_create_order()
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "RequisitionOrderWizard")

    async def test_wizard_resolves_vendor_from_supplier_list(self):
        """No vendor on the requisition — the wizard resolves it from ProductVendor."""
        vendor = await self._vendor("Acme Supply")
        product, variant = await self._product("Bolt")
        await self._supplier_price(vendor, product, 3.5)

        req = await self._requisition("REQ-1", [(variant, 10)])
        wizard = await self._wizard_for(req)
        await wizard.fetch_related("lines", "lines__vendor")
        self.assertEqual(len(wizard.lines), 1)
        self.assertEqual(wizard.lines[0].vendor.id, vendor.id)
        self.assertEqual(wizard.lines[0].unit_price, 3.5)

        await wizard.action_confirm()
        req = await get_model("PurchaseRequisition").filter(id=req.id).first()
        self.assertEqual(req.state, "Done")
        await req.fetch_related("purchase_order")
        po = req.purchase_order
        await po.fetch_related("lines", "vendor")
        self.assertEqual(po.vendor.id, vendor.id)
        self.assertEqual(len(po.lines), 1)
        self.assertEqual(po.lines[0].quantity, 10)

    async def test_wizard_groups_into_one_po_per_vendor(self):
        """Lines sourced from different vendors fan out into separate POs."""
        v1 = await self._vendor("Vendor One")
        v2 = await self._vendor("Vendor Two")
        p1, var1 = await self._product("Part A")
        p2, var2 = await self._product("Part B")
        await self._supplier_price(v1, p1, 2.0)
        await self._supplier_price(v2, p2, 5.0)

        req = await self._requisition("REQ-2", [(var1, 1), (var2, 1)])
        wizard = await self._wizard_for(req)
        await wizard.action_confirm()

        pos = await get_model("PurchaseOrder").filter(origin="REQ-2").prefetch_related("vendor").all()
        self.assertEqual(len(pos), 2)
        self.assertEqual({po.vendor.id for po in pos}, {v1.id, v2.id})

    async def test_wizard_blocks_when_no_supplier(self):
        """A line whose product has no supplier blocks confirmation."""
        _, variant = await self._product("Unsourced")
        req = await self._requisition("REQ-3", [(variant, 1)])
        wizard = await self._wizard_for(req)
        with self.assertRaises(UserError):
            await wizard.action_confirm()

    async def test_line_estimates_price_from_supplier(self):
        """Choosing a product fills the estimated price from its supplier list."""
        vendor = await self._vendor("Price Co")
        product, variant = await self._product("Priced Item")
        await self._supplier_price(vendor, product, 7.25)

        PurchaseRequisition = get_model("PurchaseRequisition")
        PurchaseRequisitionLine = get_model("PurchaseRequisitionLine")
        req = await PurchaseRequisition.create(name="REQ-EST")
        # Through the API, with nothing but the product and quantity: the line is
        # described, measured and estimated as the form would have it.
        line = await PurchaseRequisitionLine.create(requisition=req, product_variant=variant, quantity=3)
        await product.fetch_related("uom")
        self.assertEqual(line.estimated_price, 7.25)
        self.assertEqual(line.uom_id, product.uom.id)
        self.assertTrue(line.description)

    async def test_a_typed_estimate_stands_until_the_product_changes(self):
        vendor = await self._vendor("Typed Co")
        product, variant = await self._product("Typed Item")
        await self._supplier_price(vendor, product, 4.0)
        other, other_variant = await self._product("Other Item")
        await self._supplier_price(vendor, other, 9.0)

        req = await get_model("PurchaseRequisition").create(name="REQ-TYPED")
        Line = get_model("PurchaseRequisitionLine")
        line = (await Line.create(
            requisition=req, product_variant=variant, quantity=1,
            estimated_price=3.5, description="As agreed on the phone",
        ))[0]
        self.assertEqual(line.estimated_price, 3.5)
        self.assertEqual(line.description, "As agreed on the phone")

        await line.update(product_variant=other_variant.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.estimated_price, 9.0)
        self.assertNotEqual(line.description, "As agreed on the phone")

    async def test_the_form_estimates_as_the_product_is_picked(self):
        vendor = await self._vendor("Form Co")
        product, variant = await self._product("Form Item")
        await self._supplier_price(vendor, product, 6.0)
        req = await get_model("PurchaseRequisition").create(name="REQ-FORM")
        Line = get_model("PurchaseRequisitionLine")

        row = await Line.new({"requisition": req.id, "product_variant": variant.id, "quantity": 2}, False)
        row, changed = await row.trigger_ui_effects("product_variant")
        self.assertEqual(row.estimated_price, 6.0)
        self.assertIn("estimated_price", changed)
        self.assertTrue(row.description)

    async def test_convert_empty_requisition_errors(self):
        """An empty requisition can't be converted."""
        PurchaseRequisition = get_model("PurchaseRequisition")
        req = await PurchaseRequisition.create(name="REQ-EMPTY")
        with self.assertRaises(UserError):
            await req.action_create_order()


class TestRequisitionControlledEdits(TestCase):
    """The closed-requisition freeze (`PurchaseRequisition._controlled_edits`), run as a real
    purchasing role — the harness's ambient elevate() lifts it — so it bites as it does for a
    buyer: a Done or Cancelled requisition refuses an edit, and the transitions that move a
    closed one (Reset to Draft) still work."""

    # The fixtures only — subclassing would run every conversion test a second time.
    _product = TestPurchaseRequisition._product
    _vendor = TestPurchaseRequisition._vendor
    _supplier_price = TestPurchaseRequisition._supplier_price
    _requisition = TestPurchaseRequisition._requisition
    _wizard_for = TestPurchaseRequisition._wizard_for

    async def test_an_ordered_requisition_refuses_an_edit(self):
        vendor = await self._vendor("Frozen Req Vendor")
        product, variant = await self._product("Frozen Req Part")
        await self._supplier_price(vendor, product, 4.0)
        req = await self._requisition("REQ-FROZEN", [(variant, 3)])
        wizard = await self._wizard_for(req)
        await wizard.action_confirm()
        req = await get_model("PurchaseRequisition").filter(id=req.id).first()
        self.assertEqual(req.state, "Done")

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("purchase_user_group"):
                await req.update(notes="Changed after ordering")
        self.assertIn("This requisition is closed", str(caught.exception))

    async def test_a_cancelled_requisition_resets_to_draft_and_is_editable_again(self):
        _, variant = await self._product("Reset Req Part")
        req = await self._requisition("REQ-RESET", [(variant, 2)])
        PurchaseRequisition = get_model("PurchaseRequisition")

        async with self.act_as_role("purchase_user_group"):
            await req.action_cancel()
        req = await PurchaseRequisition.filter(id=req.id).first()
        self.assertEqual(req.state, "Cancelled")

        with self.assertRaises(UserError):
            async with self.act_as_role("purchase_user_group"):
                await req.update(notes="Edited while cancelled")

        async with self.act_as_role("purchase_user_group"):
            await req.action_reset_to_draft()
            req = await PurchaseRequisition.filter(id=req.id).first()
            await req.update(notes="Edited after reopening")
        req = await PurchaseRequisition.filter(id=req.id).first()
        self.assertEqual(req.state, "Draft")
        self.assertEqual(req.notes, "Edited after reopening")
