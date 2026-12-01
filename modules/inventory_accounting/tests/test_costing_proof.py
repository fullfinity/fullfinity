# SPDX-License-Identifier: Apache-2.0
"""The independent costing proof (tests/book_proofs.py `proof_costing_math`) — itself proven.

The proof rebuilds every FIFO and Average valuation from the documents and is what the
simulated year leans on to say the product is RIGHT. So it gets tests of its own: small
scenarios driven through the product's real paths (purchase receipts, outbound transfers,
vendor returns, effective dates, a move with no transfer as a till records one). Every
expected figure is worked out BY HAND below — literal numbers, the arithmetic in a comment —
never by the proof or the product. Each scenario asserts:

- the product posted exactly the hand figures;
- the proof finds nothing wrong;
- the proof DOES report a discrepancy once a posted layer's value is corrupted — so it can
  never pass by checking nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_costing_proof
"""
import importlib.util
import os
import sys
from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model, utc_now
from fullfinity.engine.context import env_ctx

from fullfinity.modules.inventory_accounting.tests.test_valuation_integrity import ValuationAuditBase


def _book_proofs():
    """tests/book_proofs.py, loaded once under its own name (the simulation imports it as
    `book_proofs` too — loading it again under a second name would make two copies)."""
    module = sys.modules.get("book_proofs")
    if module is None:
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
        here = os.path.join(root, "tests")
        if here not in sys.path:
            sys.path.insert(0, here)  # its companions (book_proofs_math, sim_compat) import by name
        spec = importlib.util.spec_from_file_location("book_proofs", os.path.join(here, "book_proofs.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules["book_proofs"] = module
        spec.loader.exec_module(module)
    return module


class CostingProofBase(ValuationAuditBase):
    async def setUp(self):
        await super().setUp()
        self.now = utc_now()

    def _ago(self, days):
        return self.now - timedelta(days=days)

    # ------------------------------------------------------------------ real product paths
    async def _buy(self, qty, unit_price, uom=None, effective=None):
        """A purchase order, confirmed, its receipt validated (dated ``effective``)."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        vals = dict(order=po.id, display_type="Product", description="proof",
                    product_variant=self.variant.id, quantity=qty, unit_price=unit_price)
        if uom is not None:
            vals["uom"] = uom.id
        line = await PurchaseOrderLine.create(**vals)
        await po.action_confirm()
        receipt = await get_model("Transfer").filter(origin=po.name).first()
        await self._finish(receipt, effective)
        return po, line

    async def _deliver(self, qty, effective=None):
        """An outbound transfer from stock to the customer (dated ``effective``)."""
        Transfer = get_model("Transfer")
        transfer = await Transfer.create(
            transfer_type=self.delivery_type, warehouse=self.warehouse,
            source_location=self.stock_loc, dest_location=self.customer_loc,
        )
        await get_model("TransferPlan").create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        return await self._finish(transfer, effective)

    async def _till_sale(self, qty):
        """A sale over the counter: the till records the move itself, with no transfer."""
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery", origin="till",
        )

    async def _finish(self, transfer, effective=None):
        Transfer = get_model("Transfer")
        for line in await get_model("TransferLine").filter(transfer=transfer.id).all():
            await line.update(done_qty=line.planned_qty)
        transfer = await Transfer.filter(id=transfer.id).first()
        if effective is not None:
            await transfer.update(effective_date=effective)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await Transfer.filter(id=transfer.id).first()

    # ------------------------------------------------------------------ reading back
    async def _issued(self, transfer=None, move=None):
        """What an issue took off the books (positive), from its live layers."""
        CostLayer = get_model("CostLayer")
        flt = {"transfer_move": move.id} if move is not None else {"transfer": transfer.id}
        rows = await CostLayer.filter(**flt, location=self.stock_loc.id).values_list("total_cost", flat=True).all()
        return round(-sum(float(v or 0) for v in rows), 2)

    async def _held(self):
        return await self._sub()

    async def _prove(self):
        from fullfinity.engine.models import Model
        await Model.flush()
        company = await get_model("Company").filter(id=self.company.id).prefetch_related("currency").first()
        with as_company(company.id):
            return await _book_proofs().proof_costing_math(company, date.today(), True)

    async def _corrupt_and_prove(self, transfer=None, move=None, by=1.0):
        """Add ``by`` to one posted layer of an issue, behind the product's back — the proof
        must notice."""
        from fullfinity.engine.models import Model
        await Model.flush()
        CostLayer = get_model("CostLayer")
        flt = {"transfer_move": move.id} if move is not None else {"transfer": transfer.id}
        layer = await CostLayer.filter(**flt, quantity__lt=0).order_by("id").first()
        await env_ctx.get().conn.execute(
            "UPDATE costlayer SET total_cost = total_cost + $1 WHERE id = $2", by, layer.id
        )
        return await self._prove()

    def _assert_clean(self, found):
        self.assertEqual(found, [], "\n".join(_book_proofs().format_item(i) for i in found))

    def _assert_caught(self, found):
        self.assertTrue(
            any(i["proof"] == "costing_math" and i.get("first") is not None for i in found),
            f"a corrupted layer went unnoticed: {found}",
        )


class TestCostingProofAverage(CostingProofBase):
    async def test_running_average_between_receipts(self):
        """(a) 10 in at 10.00 → 4 out at the average 10.00 = 40.00.
        10 more in at 13.00: on hand 6 × 10 + 10 × 13 = 60 + 130 = 190.00 for 16 units,
        average 190 / 16 = 11.875. 8 out at 11.875 = 95.00. Left: 190 − 95 = 95.00, 8 units."""
        await self._variant("Average", cost=10.0)
        await self._buy(10, 10.0)
        first = await self._deliver(4)
        await self._buy(10, 13.0)
        second = await self._deliver(8)

        self.assertEqual(await self._issued(first), 40.0)
        self.assertEqual(await self._issued(second), 95.0)
        self.assertEqual(await self._held(), (95.0, 8.0))
        self._assert_clean(await self._prove())
        self._assert_caught(await self._corrupt_and_prove(second))

    async def test_delivery_dated_before_a_later_receipt(self):
        """(b) 10 in at 10.00 dated day −10; 10 in at 30.00 dated day −2. A delivery of 5
        entered now but dated day −5 meets only the first receipt: 5 × 10.00 = 50.00.
        On hand: 5 × 10 + 10 × 30 = 50 + 300 = 350.00 for 15 units. A delivery of 3 today
        takes the average 350 / 15 = 23.3333… → 23.3333 a unit (four places), 3 × 23.3333 =
        69.9999 → 70.00. Left: 350 − 70 = 280.00, 12 units."""
        await self._variant("Average", cost=10.0)
        await self._buy(10, 10.0, effective=self._ago(10))
        await self._buy(10, 30.0, effective=self._ago(2))
        late = await self._deliver(5, effective=self._ago(5))
        today = await self._deliver(3)

        self.assertEqual(await self._issued(late), 50.0)
        self.assertEqual(await self._issued(today), 70.0)
        self.assertEqual(await self._held(), (280.0, 12.0))
        self._assert_clean(await self._prove())
        self._assert_caught(await self._corrupt_and_prove(late))

    async def test_till_sales_with_no_transfer(self):
        """(d) 10 in at 10.00; the till sells 3 at 10.00 = 30.00. 10 in at 16.00: on hand
        7 × 10 + 10 × 16 = 70 + 160 = 230.00 for 17 units, average 230 / 17 = 13.529411…
        → 13.5294. The till sells 2: 2 × 13.5294 = 27.0588 → 27.06. Left: 230 − 27.06 =
        202.94, 15 units."""
        await self._variant("Average", cost=10.0)
        await self._buy(10, 10.0)
        first = await self._till_sale(3)
        await self._buy(10, 16.0)
        second = await self._till_sale(2)

        self.assertEqual(await self._issued(move=first), 30.0)
        self.assertEqual(await self._issued(move=second), 27.06)
        self.assertEqual(await self._held(), (202.94, 15.0))
        self._assert_clean(await self._prove())
        self._assert_caught(await self._corrupt_and_prove(move=second))

    async def test_bought_by_the_pack_returned_by_half_a_pack(self):
        """(e) Bought per Pack of 6, stocked and sold per unit.
        2 packs at 60.00 a pack = 12 units at 60 / 6 = 10.00 → 120.00. 5 out at 10.00 =
        50.00. 1 pack at 78.00 = 6 units at 78 / 6 = 13.00 → 78.00: on hand 7 × 10 + 78 =
        148.00 for 13 units. Half a pack of the FIRST order goes back: 0.5 × 6 = 3 units at
        what that order's goods were received at, 10.00 → 30.00. Left: 148 − 30 = 118.00 for
        10 units, average 11.80. 2 out at 11.80 = 23.60. Left: 118 − 23.60 = 94.40, 8 units."""
        UoM = get_model("UoM")
        unit = await UoM.filter(identifier="uom_unit").first()
        pack = (await UoM.create(name="Pack of 6 (proof)", category=unit.category_id, factor=6.0, rounding=0.01))[0]
        await self._variant("Average", cost=10.0)
        po, line = await self._buy(2, 60.0, uom=pack)
        first = await self._deliver(5)
        await self._buy(1, 78.0, uom=pack)

        await po._create_return_draft(line_qty_map={line.id: 0.5})
        ret = await get_model("PurchaseReturn").filter(purchase_order=po).first()
        await ret.action_confirm()
        await ret.fetch_related("shipment")
        shipment = await self._finish(ret.shipment)
        second = await self._deliver(2)

        self.assertEqual(await self._issued(first), 50.0)
        self.assertEqual(await self._issued(shipment), 30.0)
        self.assertEqual(await self._issued(second), 23.6)
        self.assertEqual(await self._held(), (94.4, 8.0))
        self._assert_clean(await self._prove())
        self._assert_caught(await self._corrupt_and_prove(shipment))

    async def test_shipped_from_packing_after_the_average_moved(self):
        """(i) 3 in at 10.00 and 4 at 11.00: 74.00 for 7, average 10.5714. 3 picked to a
        packing location: a relocation, worth nothing to the books. 7 in at 12.00: 158.00
        for 14, average 158 / 14 = 11.285714… → 11.2857. The 3 ship from packing at
        3 × 11.2857 = 33.8571 → 33.86. Left: 158 − 33.86 = 124.14, 11 units.

        Packing is empty after the shipment and held the average of the day of the pick, so
        the difference is carried, as value, to the stock still held elsewhere — a pair of
        quantity-0 rows on the shipment, one out of packing and one into stock, netting to
        nothing. The shipment was valued at 33.86; those rows are not part of it."""
        await self._variant("Average", cost=10.0)
        packing = (await get_model("Location").create(
            name="Proof Packing", location_type="Storage", warehouse=self.warehouse.id))[0]
        Move = get_model("TransferMove")
        CostLayer = get_model("CostLayer")
        await self._buy(3, 10.0)
        await self._buy(4, 11.0)
        await Move.record(product_variant=self.variant, quantity=3, source_location=self.stock_loc,
                          dest_location=packing, move_type="Internal", origin="pick")
        await self._buy(7, 12.0)
        ship = await Move.record(product_variant=self.variant, quantity=3, source_location=packing,
                                 dest_location=self.customer_loc, move_type="Delivery", origin="ship")

        rows = await CostLayer.filter(transfer_move=ship.id).values_list("location", "quantity", "total_cost").all()
        issued = [round(float(r[2]), 2) for r in rows if float(r[1]) < 0]
        carried = sorted(round(float(r[2]), 2) for r in rows if float(r[1]) == 0)
        self.assertEqual(issued, [-33.86])
        self.assertEqual(len(carried), 2, "precondition: the shipment carries value between two locations")
        self.assertAlmostEqual(sum(carried), 0.0, places=2)
        self.assertEqual(await self._held(), (124.14, 11.0))
        self._assert_clean(await self._prove())
        self._assert_caught(await self._corrupt_and_prove(move=ship))


class TestCostingProofFifo(CostingProofBase):
    async def test_receipt_dated_before_a_delivery_is_consumed_first(self):
        """(c) 10 in at 10.00 dated day −2; 6 out today take them: 6 × 10.00 = 60.00.
        Then a receipt of 10 at 4.00 is entered, dated day −5 — before the first one. First
        in, first out by the day the goods arrived: today's 6 come from it, 6 × 4.00 =
        24.00. Left: 4 × 4 + 10 × 10 = 16 + 100 = 116.00, 14 units."""
        await self._variant("FIFO", cost=10.0)
        await self._buy(10, 10.0, effective=self._ago(2))
        out = await self._deliver(6)
        self.assertEqual(await self._issued(out), 60.0)
        await self._buy(10, 4.0, effective=self._ago(5))

        self.assertEqual(await self._issued(out), 24.0)
        self.assertEqual(await self._held(), (116.0, 14.0))
        self._assert_clean(await self._prove())
        self._assert_caught(await self._corrupt_and_prove(out))
