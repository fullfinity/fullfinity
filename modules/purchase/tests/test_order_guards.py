# SPDX-License-Identifier: Apache-2.0
"""One confirmation path, an honest Create Bill, a cancel that respects what happened,
re-sendable RFQs, reopenable requisitions and frozen agreements."""

from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.modules.purchase.tests.test_purchase import PurchaseTestBase


class TestOrderGuards(PurchaseTestBase):
    async def _service_variant(self):
        return await get_model("ProductVariant").filter(product=self.product_consumable.id).first()

    async def _po(self, quantity=10, **extra):
        variant = await self._service_variant()
        po = await self.create_po(
            lines=[{"description": "Svc", "quantity": quantity, "unit_price": 20.0, "product_variant": variant.id}]
        )
        if extra:
            await po.update(**extra)
        return await get_model("PurchaseOrder").filter(id=po.id).first()

    # -- 1. the vendor's Confirm Order passes the same checks -------------------------

    async def test_vendor_confirm_refuses_below_the_vendor_minimum(self):
        ProductVendor = get_model("ProductVendor")
        await ProductVendor.create(vendor=self.vendor, product=self.product_consumable, price=20.0, min_qty=50)
        po = await self._po(quantity=5)
        with self.assertRaises(UserError):
            await po.action_vendor_confirm()
        po = await get_model("PurchaseOrder").filter(id=po.id).first()
        self.assertEqual(po.state, "RFQ")

    async def test_vendor_confirm_refuses_overdrawing_an_agreement(self):
        Agreement = get_model("PurchaseAgreement")
        AgreementLine = get_model("PurchaseAgreementLine")
        variant = await self._service_variant()
        agreement = await Agreement.create(
            name="BPA guard", vendor=self.vendor, company=self.company, currency=self.usd,
            date_start=date(2000, 1, 1),
        )
        item = await AgreementLine.create(agreement=agreement, product_variant=variant, quantity=10, unit_price=20.0)
        await agreement.action_confirm()

        po = await self._po(quantity=25)
        line = await get_model("PurchaseOrderLine").filter(order=po.id).first()
        await line.update(agreement_line=item.id)
        with self.assertRaises(UserError):
            await po.action_vendor_confirm()

    # -- 2. Create Bill says why when there is nothing to bill ------------------------

    async def test_create_bill_refuses_with_a_reason_when_nothing_is_billable(self):
        # An order with nothing billable on it — here, no product lines at all. (With
        # Inventory, the everyday case is an order billed on receipt that has received
        # nothing yet; the reason given then says so.)
        po = await self.create_po(lines=[{"display_type": "Section", "description": "Notes only"}])
        await po.action_confirm()
        po = await get_model("PurchaseOrder").filter(id=po.id).first()
        self.assertEqual(po.bill_status, "Nothing to Bill")
        with self.assertRaises(UserError) as ctx:
            await po.action_create_bill()
        self.assertIn("nothing to bill", str(ctx.exception))

        wizard = await get_model("CreateBillWizard").new({"order": po.id, "bill_date": date.today()})
        with self.assertRaises(UserError):
            await wizard.action_create_bill()

    # -- 3. the wizard starts from the order's vendor reference -----------------------

    async def test_bill_wizard_defaults_the_orders_vendor_reference(self):
        po = await self._po(vendor_reference="VND-7781")
        await po.action_confirm()
        defaults = await get_model("CreateBillWizard")._default_get({"active_id": po.id, "default_order": po.id})
        self.assertEqual(defaults.get("vendor_reference"), "VND-7781")

        wizard = await get_model("CreateBillWizard").new({"order": po.id, "bill_date": date.today()})
        await wizard.action_create_bill()
        line = await get_model("PurchaseOrderLine").filter(order=po.id).prefetch_related("bill_lines").first()
        bill_line = list(line.bill_lines)[0]
        await bill_line.fetch_related("financial_document")
        bill = bill_line.financial_document
        self.assertEqual(bill.reference, "VND-7781")

    # -- 4. a billed order cannot be cancelled ----------------------------------------

    async def test_cancel_refused_once_billed(self):
        po = await self._po(quantity=10)
        await po.action_confirm()
        line = await get_model("PurchaseOrderLine").filter(order=po.id).first()
        bill, bill_lines = await self.create_vendor_bill(lines=[{"quantity": 4, "unit_price": 20.0}])
        await line.update(bill_lines=[["link", bill_lines[0].id]])
        await bill.post()

        po = await get_model("PurchaseOrder").filter(id=po.id).first()
        with self.assertRaises(UserError):
            await po.action_cancel()
        po = await get_model("PurchaseOrder").filter(id=po.id).first()
        self.assertEqual(po.state, "Purchase Order")

    async def test_unbilled_confirmed_order_can_still_be_cancelled(self):
        po = await self._po()
        await po.action_confirm()
        po = await get_model("PurchaseOrder").filter(id=po.id).first()
        await po.action_cancel()
        po = await get_model("PurchaseOrder").filter(id=po.id).first()
        self.assertEqual(po.state, "Cancelled")

    # -- 6. the bill policy default follows the company being acted for ---------------

    async def test_bill_policy_default_follows_the_acting_company(self):
        CompanyConfig = get_model("CompanyConfig")
        company_b = await get_model("Company").create(name="Policy B Co", currency=self.usd.id)
        await CompanyConfig.set_value("purchase_bill_policy", "Received Quantities", company_b.id)
        await CompanyConfig.set_value("purchase_bill_policy", "Ordered Quantities", self.company.id)
        with as_company(company_b.id):
            record = await get_model("PurchaseOrder").new({})
            self.assertEqual(record.bill_policy, "Received Quantities")

    # -- 10. a cancelled requisition reopens ------------------------------------------

    async def test_requisition_reset_only_from_cancelled(self):
        Requisition = get_model("PurchaseRequisition")
        req = await Requisition.create(name="REQ guard")
        with self.assertRaises(UserError):
            await req.action_reset_to_draft()
        await req.action_cancel()
        req = await Requisition.filter(id=req.id).first()
        await req.action_reset_to_draft()
        req = await Requisition.filter(id=req.id).first()
        self.assertEqual(req.state, "Draft")

    # -- 11. a confirmed agreement holds still ----------------------------------------

    async def test_confirmed_agreement_refuses_line_changes(self):
        Agreement = get_model("PurchaseAgreement")
        AgreementLine = get_model("PurchaseAgreementLine")
        variant = await self._service_variant()
        agreement = await Agreement.create(
            name="BPA frozen", vendor=self.vendor, company=self.company, currency=self.usd,
        )
        await AgreementLine.create(agreement=agreement, product_variant=variant, quantity=10, unit_price=20.0)
        await agreement.action_confirm()

        agreement = await Agreement.filter(id=agreement.id).first()
        async with self.act_as_role("purchase_manager_group"):
            with self.assertRaises(UserError):
                await agreement.update(lines=[["create", {"product_variant": variant.id, "quantity": 1}]])
        # Revision goes through Reset to Draft.
        await agreement.action_reset_to_draft()
        agreement = await Agreement.filter(id=agreement.id).first()
        self.assertEqual(agreement.state, "Draft")
