# SPDX-License-Identifier: Apache-2.0
"""End-to-end perpetual valuation driven through real Purchase and Sale orders.

`test_perpetual.py` drives the cost-layer choke point directly via
`TransferMove.record`. This file instead exercises the *whole* flow a user runs:
confirm a Purchase Order -> validate its receipt -> assert the inventory valuation
entry; then confirm a Sale Order -> validate its delivery -> assert the COGS entry.
That covers the seam `purchase_inventory` / `sale_inventory` never touched
(neither depends on `inventory_accounting`, so their own tests assert no GL).

The receipt posting lives in `inventory_accounting` (a generic `CostLayer`
override). Installing `sale_inventory` alongside it also pulls the implicit
`sale_inventory_accounting` bridge, so a *sale-linked* delivery defers its cost to
Deferred COGS (Dr Deferred COGS / Cr Stock Valuation) rather than expensing it at
shipment — the customer invoice recognizes it to COGS. This test asserts that
end-to-end deferral; COGS-at-invoice recognition is covered in the bridge's own
`test_deferred_cogs.py`.

Standard costing keeps the amounts deterministic: the receipt is valued at the
product's standard cost (cost_price), so Dr Stock Valuation / Cr GRNI =
qty * cost_price, and the delivery defers that same cost.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module inventory_accounting
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class PerpetualE2EBase(TestCase):
    # A `--module inventory_accounting` run installs only it + deps (inventory, invoicing). The
    # PO/SO flow needs purchase + sales too; the two bridges pull those in.
    requires_modules = ["purchase_inventory", "sale_inventory"]

    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")
        CompanyConfig = get_model("CompanyConfig")

        self.company = await Company.create(name="Perp E2E Co")
        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        await self.company.update(currency=self.currency.id)

        self.valuation = await Account.create(name="E2E Stock Valuation", code="VAL-E2E", type="Current Assets")
        self.grir = await Account.create(name="E2E GRNI", code="GRIR-E2E", type="Current Liability")
        self.cogs = await Account.create(name="E2E COGS", code="COGS-E2E", type="Expense")
        self.deferred = await Account.create(name="E2E Deferred COGS", code="DEF-E2E", type="Current Assets", reconcile=True)
        self.adjustment = await Account.create(name="E2E Stock Adjustment", code="ADJ-E2E", type="Expense")
        for acct in (self.valuation, self.grir, self.cogs, self.deferred, self.adjustment):
            await acct.update(companies=[["link", self.company.id]])

        self.seq = await Sequence.create(name="E2E Inv Seq", prefix="INVE2E-", next_number=1, size=5)
        self.journal = await Journal.create(
            name="E2E Inventory Journal", type="Miscellaneous",
            company=self.company.id, currency=self.currency.id, numbering_sequence=self.seq.id,
        )
        await CompanyConfig.set_value("inventory_journal", self.journal.id, self.company.id)

        # Supplier/Customer locations must exist before the warehouse is created —
        # its auto-provisioning wires the receipt/delivery transfer types to them.
        self.supplier_loc = await Location.create(name="E2E Supplier", location_type="Supplier")
        self.customer_loc = await Location.create(name="E2E Customer", location_type="Customer")

        self.warehouse = await Warehouse.create(name="E2E WH", code="E2W", company=self.company)
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock
        self.receipt_type = await TransferType.filter(code="E2W-IN", warehouse=self.warehouse).first()
        self.delivery_type = await TransferType.filter(code="E2W-OUT", warehouse=self.warehouse).first()

        self.category = await ProductCategory.create(name="Perp E2E Cat", costing_method="Standard")
        await self.category.update(
            stock_valuation_account=self.valuation.id,
            grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id,
            expense_account=self.cogs.id,
            # Present because the sale_inventory_accounting bridge is installed (see docstring);
            # a sale-linked delivery defers to this account instead of expensing to COGS.
            deferred_cogs_account=self.deferred.id,
        )
        self.product = await Product.create(
            name="Perp E2E Widget", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=10.0,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.pricelist = (
            await Pricelist.filter(active=True).first()
            or await Pricelist.create(name="E2E Pricelist", currency=self.currency.id)
        )
        self.vendor = await Contact.create(name="E2E Vendor", is_vendor=True)
        self.customer = await Contact.create(name="E2E Buyer")

        await CompanyConfig.set_value("perpetual_inventory", True, self.company.id)

    async def _validate(self, transfer):
        """Mark every line fully done and validate. The PO/SO flow already confirms
        and explodes the transfer into lines, so it arrives here past Draft; validating
        records the moves, which fires the cost-layer/GL choke point."""
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def _receive_po(self, qty, unit_price):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="E2E Widget",
            product_variant=self.variant.id, quantity=qty, unit_price=unit_price,
        )
        await po.action_confirm()
        receipt = await Transfer.filter(origin=po.name).first()
        await self._validate(receipt)
        return receipt

    async def _deliver_so(self, qty, unit_price):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        order = await SaleOrder.create(
            contact=self.customer.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="E2E Widget",
            product_variant=self.variant.id, quantity=qty, unit_price=unit_price,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        await self._validate(delivery)
        return delivery

    async def _entries(self):
        JournalEntry = get_model("JournalEntry")
        return await JournalEntry.filter(journal=self.journal).prefetch_related("lines", "lines__account").all()

    def _leg(self, entry, account):
        for line in entry.lines or []:
            if line.account and line.account.id == account.id:
                return line
        return None


class TestPerpetualE2E(PerpetualE2EBase):
    async def test_po_receipt_posts_valuation_entry(self):
        # Receive 10 (line price $8, but Standard valuation follows cost_price $10 -> 100).
        await self._receive_po(10, unit_price=8.0)
        entries = await self._entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.state, "Posted")
        self.assertAlmostEqual(self._leg(entry, self.valuation).debit, 100.0, places=2)
        self.assertAlmostEqual(self._leg(entry, self.grir).credit, 100.0, places=2)

    async def test_so_delivery_defers_cogs(self):
        # Seed a real layer + on-hand via the PO receipt, then ship 4 @ cost $10.
        # With the sales bridge installed, the sale-linked delivery DEFERS the cost:
        # Dr Deferred COGS 40 / Cr Stock Valuation 40 — COGS stays untouched until invoicing.
        await self._receive_po(10, unit_price=8.0)
        await self._deliver_so(4, unit_price=15.0)

        entries = await self._entries()
        deferral_entries = [e for e in entries if self._leg(e, self.deferred)]
        self.assertEqual(len(deferral_entries), 1)
        entry = deferral_entries[0]
        self.assertEqual(entry.state, "Posted")
        self.assertAlmostEqual(self._leg(entry, self.deferred).debit, 40.0, places=2)
        self.assertAlmostEqual(self._leg(entry, self.valuation).credit, 40.0, places=2)
        # No COGS is recognized at shipment.
        self.assertEqual([e for e in entries if self._leg(e, self.cogs)], [])
