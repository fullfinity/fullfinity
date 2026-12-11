# SPDX-License-Identifier: Apache-2.0
"""What each extra LINE costs the everyday document flows, in queries — with a ceiling.

A flow that does per-line work one row at a time stays correct and green while getting
slower with every line, and nothing raises: it is found only when someone measures. That is
how validating a delivery reached 145 queries a line (#368, #379–#382, #385). Each test runs
its flow on a small and a larger document and asserts the SLOPE — queries per added line — so
a fixed cost added elsewhere does not trip it, and a per-line regression does.

Ceilings carry about 50% headroom over what the flows cost when they were set. A legitimate
new per-line step may raise one; read what the step costs first — the failure lists the
statements that repeat most.
"""

from collections import Counter
from datetime import date
import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

SMALL, LARGE = 2, 6

# Queries per added line. Measured when set: sale confirm 17, delivery 36, invoice 13,
# post 3, payment 1, purchase confirm 10, receipt 22.
CEILINGS = {
    "confirm a sale": 26,
    "validate a delivery": 54,
    "create an invoice": 20,
    "post an invoice": 6,
    "register a payment": 4,
    "confirm a purchase": 16,
    "validate a receipt": 33,
}


class TestFlowQueryScaling(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        Variant = get_model("ProductVariant")
        self.variants = []
        warehouses = await get_model("Warehouse").filter().all()
        await warehouses.fetch_related("location_stock")
        for i in range(LARGE):
            product = await Product.create(name=f"Scaling Product {i}", track_inventory=True, sale_price=10.0)
            variant = await Variant.filter(product=product.id).first()
            for warehouse in warehouses:
                await get_model("StockLevel").update_quantity(
                    product_variant=variant, location=warehouse.location_stock, quantity_change=1000
                )
            self.variants.append(variant)
        self.customer = await get_model("Contact").create(name="Scaling Customer", is_customer=True)
        self.vendor = await get_model("Contact").create(name="Scaling Vendor", is_vendor=True)
        self.bank = await get_model("Journal").filter(type="Bank").first()
        self.costs = {}

    async def _measure(self, flow, lines, action):
        async with self.count_queries() as statements:
            await action()
        self.costs.setdefault(flow, {})[lines] = list(statements)

    async def _all_done(self, transfers):
        for transfer in transfers:
            for line in await get_model("TransferLine").filter(transfer=transfer.id).all():
                await line.update(done_qty=line.planned_qty)

    async def _validate(self, transfers):
        for transfer in transfers:
            await transfer.with_ctx(skip_validate_wizard=True).action_validate()

    async def _sale_cycle(self, lines):
        order = await get_model("SaleOrder").create(contact=self.customer.id)
        for variant in self.variants[:lines]:
            await get_model("SaleOrderLine").create(
                order=order.id, display_type="Product", product_variant=variant.id,
                quantity=2, description="Scaling", unit_price=10.0,
            )
        await self._measure("confirm a sale", lines, order.action_confirm)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        deliveries = await get_model("Transfer").filter(origin=order.name).all()
        await self._all_done(deliveries)
        await self._measure("validate a delivery", lines, lambda: self._validate(deliveries))

        async def invoice():
            wizard = await get_model("CreateInvoiceWizard").new({"order": order.id, "invoice_type": "Regular"})
            await wizard.action_create_invoice()

        await self._measure("create an invoice", lines, invoice)
        document = await get_model("FinancialDocument").filter(lines__sale_lines__order=order.id).first()
        await self._measure("post an invoice", lines, document.post)
        document = await get_model("FinancialDocument").filter(id=document.id).first()

        async def pay():
            wizard = await get_model("RecordPaymentWizard").new({
                "financial_document": document.id, "amount": document.total_due, "date": date.today(),
                "journal": self.bank.id, "currency": document.currency_id, "invoice_number": document.number,
                "amount_due": document.total_due, "invoice_total": document.total_amount,
            })
            await wizard.action_confirm()

        await self._measure("register a payment", lines, pay)

    async def _purchase_cycle(self, lines):
        order = await get_model("PurchaseOrder").create(vendor=self.vendor.id)
        for variant in self.variants[:lines]:
            await get_model("PurchaseOrderLine").create(
                order=order.id, display_type="Product", description="Scaling",
                product_variant=variant.id, quantity=5, unit_price=4.0,
            )
        await self._measure("confirm a purchase", lines, order.action_confirm)
        order = await get_model("PurchaseOrder").filter(id=order.id).first()
        receipts = await get_model("Transfer").filter(origin=order.name).all()
        await self._all_done(receipts)
        await self._measure("validate a receipt", lines, lambda: self._validate(receipts))

    async def test_each_extra_line_stays_cheap(self):
        # A first cycle warms what is loaded once per process (registries, sequences), so the
        # small run is not charged for it.
        for cycle in (self._sale_cycle, self._purchase_cycle):
            await cycle(SMALL)
        self.costs = {}
        for cycle in (self._sale_cycle, self._purchase_cycle):
            await cycle(SMALL)
            await cycle(LARGE)

        over = []
        for flow, ceiling in CEILINGS.items():
            small, large = self.costs[flow][SMALL], self.costs[flow][LARGE]
            per_line = (len(large) - len(small)) / (LARGE - SMALL)
            if per_line > ceiling:
                repeated = Counter(re.sub(r"\$\d+", "$", s)[:160] for s in large).most_common(8)
                over.append(
                    f"{flow}: {per_line:.1f} queries per added line (ceiling {ceiling}); "
                    f"most repeated at {LARGE} lines:\n      "
                    + "\n      ".join(f"{count:4d}  {statement}" for statement, count in repeated)
                )
        self.assertEqual(over, [], "a flow's cost per line grew:\n  " + "\n  ".join(over))
