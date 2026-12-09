# SPDX-License-Identifier: Apache-2.0
"""Tests for the redesigned landed costs (LandedCost).

Validating a landed cost distributes each cost line — by its own split method —
across the received goods of one or more receipts, posts value-only Adjustment cost
layers, and (when automated inventory valuation is on) a capitalization journal entry.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module landed_cost -k test_landed_cost
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


class LandedCostTestBase(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.company = await Company.create(name="LC Test Co")
        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.src = await Location.create(name="LC Supplier", location_type="Supplier")
        self.dest = await Location.create(name="LC Stock", location_type="Storage")
        self.warehouse = await Warehouse.create(name="LC WH", code="LCWH", company=self.company)
        self.transfer_type = await TransferType.create(
            name="LC Receipts",
            code="LC-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src,
            default_dest_location=self.dest,
        )
        # weight: A=2, B=1 per unit
        self.product_a = await Product.create(name="LC Product A", track_inventory=True, tracking="None", weight=2.0)
        self.variant_a = await ProductVariant.filter(product=self.product_a).first()
        self.product_b = await Product.create(name="LC Product B", track_inventory=True, tracking="None", weight=1.0)
        self.variant_b = await ProductVariant.filter(product=self.product_b).first()
        self.freight = await Product.create(name="Freight", track_inventory=False, is_landed_cost=True)
        self.duty = await Product.create(name="Duty", track_inventory=False, is_landed_cost=True)

    async def _receipt(self, specs, warehouse=None, company=None):
        Transfer = get_model("Transfer")
        CostLayer = get_model("CostLayer")
        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=warehouse or self.warehouse,
            source_location=self.src,
            dest_location=self.dest,
        )
        for variant, qty, cost in specs:
            await CostLayer.create(
                product_variant=variant,
                location=self.dest,
                quantity=qty,
                remaining_qty=qty,
                unit_cost=cost,
                move_type="Receipt",
                transfer=transfer,
                company=company or self.company,
                currency=self.currency,
            )
        return transfer

    async def _value(self, variant):
        CostLayer = get_model("CostLayer")
        layers = await CostLayer.filter(product_variant=variant).all()
        return round(sum(l.total_cost or 0 for l in layers), 2)

    async def _make_lc(self, transfers, lines):
        """lines: list of (product, amount, split_method)."""
        LandedCost = get_model("LandedCost")
        LandedCostLine = get_model("LandedCostLine")
        lc = await LandedCost.create(company=self.company, applies_to="Receipts", currency=self.currency)
        await lc.update(transfers=[["link", t.id] for t in transfers])
        for product, amount, split in lines:
            await LandedCostLine.create(
                landed_cost=lc.id, product=product.id, description=product.name, amount=amount, split_method=split
            )
        return lc


class TestLandedCost(LandedCostTestBase):
    async def test_split_by_value(self):
        # A: 10 @ 30 = 300 ; B: 10 @ 10 = 100 ; total value 400. Freight 100 by value.
        transfer = await self._receipt([(self.variant_a, 10, 30.0), (self.variant_b, 10, 10.0)])
        lc = await self._make_lc([transfer], [(self.freight, 100.0, "By Value")])
        await lc.action_validate()

        lc = await get_model("LandedCost").filter(id=lc.id).first()
        self.assertEqual(lc.state, "Posted")
        self.assertAlmostEqual(await self._value(self.variant_a), 375.0, places=2)
        self.assertAlmostEqual(await self._value(self.variant_b), 125.0, places=2)

    async def test_split_by_quantity(self):
        # A: 30 @ 1 ; B: 10 @ 1 ; total qty 40. Duty 80 by quantity.
        transfer = await self._receipt([(self.variant_a, 30, 1.0), (self.variant_b, 10, 1.0)])
        lc = await self._make_lc([transfer], [(self.duty, 80.0, "By Quantity")])
        await lc.action_validate()
        self.assertAlmostEqual(await self._value(self.variant_a), 90.0, places=2)  # 30 + 60
        self.assertAlmostEqual(await self._value(self.variant_b), 30.0, places=2)  # 10 + 20

    async def test_multiple_receipts(self):
        # Two separate receipts; freight 100 by value across both.
        t1 = await self._receipt([(self.variant_a, 10, 30.0)])  # value 300
        t2 = await self._receipt([(self.variant_b, 10, 10.0)])  # value 100
        lc = await self._make_lc([t1, t2], [(self.freight, 100.0, "By Value")])
        await lc.action_validate()
        self.assertAlmostEqual(await self._value(self.variant_a), 375.0, places=2)
        self.assertAlmostEqual(await self._value(self.variant_b), 125.0, places=2)

    async def test_per_line_split_methods(self):
        # A: 10 @ 30 (val 300, qty 10) ; B: 10 @ 10 (val 100, qty 10).
        # Freight 100 by value → A 75, B 25. Duty 40 by quantity → A 20, B 20.
        transfer = await self._receipt([(self.variant_a, 10, 30.0), (self.variant_b, 10, 10.0)])
        lc = await self._make_lc(
            [transfer], [(self.freight, 100.0, "By Value"), (self.duty, 40.0, "By Quantity")]
        )
        await lc.action_validate()
        self.assertAlmostEqual(await self._value(self.variant_a), 395.0, places=2)  # 300 + 75 + 20
        self.assertAlmostEqual(await self._value(self.variant_b), 145.0, places=2)  # 100 + 25 + 20

    async def test_split_by_weight(self):
        # A weight 2×10 = 20 ; B weight 1×10 = 10 ; total 30. Freight 90 by weight.
        transfer = await self._receipt([(self.variant_a, 10, 30.0), (self.variant_b, 10, 10.0)])
        lc = await self._make_lc([transfer], [(self.freight, 90.0, "By Weight")])
        await lc.action_validate()
        self.assertAlmostEqual(await self._value(self.variant_a), 360.0, places=2)  # 300 + 60
        self.assertAlmostEqual(await self._value(self.variant_b), 130.0, places=2)  # 100 + 30

    async def test_split_equal(self):
        # Two bases, freight 100 split equally → 50 each.
        transfer = await self._receipt([(self.variant_a, 10, 30.0), (self.variant_b, 10, 10.0)])
        lc = await self._make_lc([transfer], [(self.freight, 100.0, "Equal")])
        await lc.action_validate()
        self.assertAlmostEqual(await self._value(self.variant_a), 350.0, places=2)  # 300 + 50
        self.assertAlmostEqual(await self._value(self.variant_b), 150.0, places=2)  # 100 + 50

    async def test_validate_requires_cost_line(self):
        transfer = await self._receipt([(self.variant_a, 5, 10.0)])
        LandedCost = get_model("LandedCost")
        lc = await LandedCost.create(company=self.company, applies_to="Receipts", currency=self.currency)
        await lc.update(transfers=[["link", transfer.id]])
        with self.assertRaises(UserError):
            await lc.action_validate()

    async def test_company_mismatch_rejected(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        other_company = await Company.create(name="Other Co")
        other_wh = await Warehouse.create(name="Other WH", code="OWH", company=other_company)
        transfer = await self._receipt([(self.variant_a, 5, 10.0)], warehouse=other_wh, company=other_company)
        # Another company's receipt is refused when it is linked — before any cost is
        # allocated (validation's own check covers a receipt re-companied afterwards).
        with self.assertRaises(ValidationError):
            await self._make_lc([transfer], [(self.freight, 50.0, "By Value")])

    async def test_cancel_reverses(self):
        transfer = await self._receipt([(self.variant_a, 10, 30.0)])
        lc = await self._make_lc([transfer], [(self.freight, 100.0, "By Value")])
        await lc.action_validate()
        self.assertAlmostEqual(await self._value(self.variant_a), 400.0, places=2)  # 300 + 100

        await lc.action_cancel()
        lc = await get_model("LandedCost").filter(id=lc.id).first()
        self.assertEqual(lc.state, "Cancelled")
        self.assertAlmostEqual(await self._value(self.variant_a), 300.0, places=2)  # reversed


class TestCreateFromVendorBill(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="Bill Co")
        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        await self.company.update(currency=self.currency.id)
        self.contact = await Contact.create(name="Vendor X")

        self.payable = await Account.create(name="AP", code="AP-LCB", type="Payable")
        self.expense = await Account.create(name="Freight Expense", code="FEXP-LCB", type="Expense")
        for acct in (self.payable, self.expense):
            await acct.update(companies=[["link", self.company.id]])
        self.seq = await Sequence.create(name="Bill Seq LCB", prefix="BILL-", next_number=1, size=5)
        self.journal = await Journal.create(
            name="Purchase Journal LCB", type="Purchase", default_account=self.payable.id,
            company=self.company.id, currency=self.currency.id, numbering_sequence=self.seq.id,
        )

        self.freight = await Product.create(name="Freight LCB", track_inventory=False, is_landed_cost=True)
        self.freight_variant = await ProductVariant.filter(product=self.freight).first()
        self.widget = await Product.create(name="Widget LCB", track_inventory=True, tracking="None")
        self.widget_variant = await ProductVariant.filter(product=self.widget).first()

    async def test_create_from_vendor_bill(self):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        LandedCost = get_model("LandedCost")

        bill = await FinancialDocument.create(
            type="Vendor Bill", company=self.company.id, currency=self.currency.id,
            contact=self.contact.id, journal=self.journal.id, date=date.today(), due_date=date.today(),
        )
        # A landed-cost product line and an ordinary goods line.
        await FinancialDocumentLine.create(
            financial_document=bill.id, product=self.freight_variant.id, description="Freight",
            quantity=1, unit_price=100.0, account=self.expense.id,
        )
        await FinancialDocumentLine.create(
            financial_document=bill.id, product=self.widget_variant.id, description="Widget",
            quantity=2, unit_price=50.0,
        )

        await bill.action_create_landed_cost()

        lc = (
            await LandedCost.filter(vendor_bill=bill)
            .prefetch_related("cost_lines", "cost_lines__product", "cost_lines__account")
            .first()
        )
        self.assertIsNotNone(lc)
        # Only the landed-cost product line becomes a cost line.
        self.assertEqual(len(lc.cost_lines or []), 1)
        line = lc.cost_lines[0]
        self.assertEqual(line.product.id, self.freight.id)
        self.assertAlmostEqual(line.amount, 100.0, places=2)
        self.assertEqual(line.account.id, self.expense.id)

    async def test_create_from_vendor_bill_without_landed_cost_lines_raises(self):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        bill = await FinancialDocument.create(
            type="Vendor Bill", company=self.company.id, currency=self.currency.id,
            contact=self.contact.id, journal=self.journal.id, date=date.today(), due_date=date.today(),
        )
        await FinancialDocumentLine.create(
            financial_document=bill.id, product=self.widget_variant.id, description="Widget",
            quantity=2, unit_price=50.0,
        )
        with self.assertRaises(UserError):
            await bill.action_create_landed_cost()


class TestLandedCostAppliesToMigration(LandedCostTestBase):
    async def test_ledger_data_1_earlier_landed_costs_apply_to_receipts(self):
        """Every landed cost from before `applies_to` listed receipts. Whatever the column
        was filled with on upgrade (the default answers Purchase Orders once Purchase is
        installed), the step puts them back on Receipts so recomputing keeps their receipts."""
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.models import Model
        from fullfinity.modules.landed_cost.migrations import landed_costs_say_what_they_apply_to

        transfer = await self._receipt([(self.variant_a, 2, 10.0)])
        lc = await self._make_lc([transfer], [(self.freight, 10.0, "By Value")])
        await Model.flush()
        await env_ctx.get().conn.execute(
            "UPDATE landedcost SET applies_to = 'Something Else' WHERE id = $1", lc.id
        )
        await landed_costs_say_what_they_apply_to(env_ctx.get())
        row = await env_ctx.get().conn.fetchrow("SELECT applies_to FROM landedcost WHERE id = $1", lc.id)
        self.assertEqual(row["applies_to"], "Receipts")
