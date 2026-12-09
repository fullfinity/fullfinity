# SPDX-License-Identifier: Apache-2.0
"""Under Average costing a landed cost is capitalised by POOL SHARE.

The units of an Average product are indistinguishable: every issue since a receipt took its
share of the pool, and so of what that receipt's goods cost. So a landed cost on the receipt
is capitalised for the share of it the pool still holds — (1 − issued / pool) for each issue
since — and the rest is cost of sales. It used to follow which LAYER each issue happened to
consume: three units sold out of the opening stock left the receipt's layer untouched, and
the whole freight was capitalised as if none of the receipt had gone. Found by the
independent hand-check of the simulated year (the US desk lamp carried 710.30 where the
pooled answer is 693.12).

FIFO keeps its layer-based treatment — there the units ARE the receipt's.

Every figure is worked out by hand in the docstrings. The independent costing proof
(tests/book_proofs.py `proof_costing_math`) must agree, and must notice a corrupted layer.

Run with:
    ./fullfinity-server -c config.yaml test --module landed_cost -k test_landed_cost_pooled
"""
from datetime import date, datetime, time, timedelta

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.inventory_accounting.tests.test_costing_proof import _book_proofs
from fullfinity.modules.landed_cost.tests.test_landed_cost_valuation import LandedCostValuationBase


class PooledBase(LandedCostValuationBase):
    async def _count_in(self, qty, unit_cost):
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, dest_location=self.stock_loc,
            move_type="Adjustment", unit_cost=unit_cost, origin="opening count",
        )

    async def _sell(self, qty):
        """A sale over the counter: a move with no transfer."""
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery", origin="till",
        )

    async def _issued(self, move):
        rows = await get_model("CostLayer").filter(transfer_move=move.id).values_list("total_cost", flat=True).all()
        return round(-sum(float(v or 0) for v in rows), 2)

    async def _prove(self):
        from fullfinity.engine.models import Model
        await Model.flush()
        company = await get_model("Company").filter(id=self.company.id).prefetch_related("currency").first()
        with as_company(company.id):
            return await _book_proofs().proof_costing_math(company, date.today(), True)



class TestLandedCostPooledShare(PooledBase):
    async def test_average_landed_cost_follows_the_pool(self):
        """(f) Average, cost 10.
        Count in 4 at 10.00 = 40.00.                       pool  4 units,  40.00
        Receipt R1: 6 at 15.00 = 90.00.                    pool 10 units, 130.00 (13.00)
        Sell 3 at 13.00 = 39.00.                           pool  7 units,  91.00
        Landed cost 10.00 on R1. Since R1 the sale of 3 of 10 left 7/10 of it in the pool:
          capitalised 10 × 0.7 = 7.00, cost of sales 3.00. pool  7 units,  98.00 (14.00)
          (Following layers instead, the 3 came out of the count and all 10.00 was kept.)
        Sell 2 at 14.00 = 28.00.                           pool  5 units,  70.00
        Receipt R2: 5 at 20.00 = 100.00.                   pool 10 units, 170.00 (17.00)
        Sell 4 at 17.00 = 68.00.                           pool  6 units, 102.00
        Landed cost 12.00 on R2. 4 of 10 sold since: kept 12 × 0.6 = 7.20, cost of sales
          4.80.                                            pool  6 units, 109.20 (18.20)
        Sell 1 at 18.20 = 18.20.                           pool  5 units,  91.00
        Cost of sales: 39 + 28 + 68 + 18.20 + 3.00 + 4.80 = 161.00.
        """
        await self._variant("Average", cost=10.0)
        await self._count_in(4, 10.0)
        r1 = await self._receive(6, 15.0)
        first = await self._sell(3)
        lc1 = await self._landed_cost(r1, 10.0)
        second = await self._sell(2)
        r2 = await self._receive(5, 20.0)
        third = await self._sell(4)
        lc2 = await self._landed_cost(r2, 12.0)
        fourth = await self._sell(1)

        self.assertEqual(await self._issued(first), 39.0)
        self.assertEqual(await self._issued(second), 28.0)
        self.assertEqual(await self._issued(third), 68.0)
        self.assertEqual(await self._issued(fourth), 18.2)
        capitalized = {}
        for lc in (lc1, lc2):
            rows = await get_model("CostLayer").filter(landed_cost=lc.id).values_list("total_cost", flat=True).all()
            capitalized[lc.id] = round(sum(float(v or 0) for v in rows), 2)
        self.assertEqual(capitalized[lc1.id], 7.0)
        self.assertEqual(capitalized[lc2.id], 7.2)
        self.assertEqual(await self._sub(), (91.0, 5.0))
        self.assertEqual(await self._gl(self.valuation), 91.0)
        self.assertEqual(await self._gl(self.cogs), 161.0)

        found = await self._prove()
        self.assertEqual(found, [], "\n".join(_book_proofs().format_item(i) for i in found))

        # Behind the product's back, a sale's posted value changes: the proof must say so.
        from fullfinity.engine.models import Model
        await Model.flush()
        layer = await get_model("CostLayer").filter(transfer_move=fourth.id, quantity__lt=0).first()
        await env_ctx.get().conn.execute("UPDATE costlayer SET total_cost = total_cost - 1 WHERE id = $1", layer.id)
        found = await self._prove()
        self.assertTrue(any(i["proof"] == "costing_math" and i.get("first") is not None for i in found), found)

    async def test_fifo_landed_cost_still_follows_the_layers(self):
        """FIFO, cost 10. Count in 4 at 10.00; R1 6 at 15.00; sell 3 — FIFO takes them
        from the count: 30.00. Landed cost 10.00 on R1: all 6 of R1's units are still
        here, so all 10.00 is capitalised. On hand: 1 × 10 + 6 × 15 + 10 = 110.00, 7 units."""
        await self._variant("FIFO", cost=10.0)
        await self._count_in(4, 10.0)
        r1 = await self._receive(6, 15.0)
        sale = await self._sell(3)
        await self._landed_cost(r1, 10.0)

        self.assertEqual(await self._issued(sale), 30.0)
        self.assertEqual(await self._sub(), (110.0, 7.0))
        found = await self._prove()
        self.assertEqual(found, [], "\n".join(_book_proofs().format_item(i) for i in found))


class TestLandedCostPooledBackdated(PooledBase):
    """A movement dated back into the history a pooled landed cost was split against splits
    it again, as if everything had been recorded in date order: (g) a sale, (h) a receipt.
    Scenario (f), dated: count day −10, R1 day −9, sell 3 day −8, landed cost 1, sell 2
    day −7, R2 day −6, sell 4 day −5, landed cost 2, sell 1 day −4."""

    async def setUp(self):
        await super().setUp()
        from fullfinity.engine.base import utc_now
        self.now = utc_now()

    def _ago(self, days):
        return self.now - timedelta(days=days)

    async def _record(self, qty, source, dest, move_type, days, unit_cost=None, transfer=None):
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=source, dest_location=dest,
            move_type=move_type, unit_cost=unit_cost, transfer=transfer, move_date=self._ago(days),
            origin="dated",
        )

    async def _received(self, qty, unit_cost, days):
        transfer = await get_model("Transfer").create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_loc, dest_location=self.stock_loc,
        )
        await self._record(qty, self.supplier_loc, self.stock_loc, "Receipt", days, unit_cost, transfer)
        return transfer

    async def _sold(self, qty, days):
        return await self._record(qty, self.stock_loc, self.customer_loc, "Delivery", days)

    async def _scenario(self):
        await self._variant("Average", cost=10.0)
        await self._record(4, None, self.stock_loc, "Adjustment", 10, unit_cost=10.0)
        r1 = await self._received(6, 15.0, 9)
        sales = [await self._sold(3, 8)]
        lc1 = await self._landed_cost(r1, 10.0)
        sales.append(await self._sold(2, 7))
        r2 = await self._received(5, 20.0, 6)
        sales.append(await self._sold(4, 5))
        lc2 = await self._landed_cost(r2, 12.0)
        sales.append(await self._sold(1, 4))
        # Before any back date: scenario (f)'s figures.
        self.assertEqual([await self._issued(m) for m in sales], [39.0, 28.0, 68.0, 18.2])
        return sales, lc1, lc2

    async def _capitalized(self, lc):
        rows = await get_model("CostLayer").filter(landed_cost=lc.id).values_list("total_cost", flat=True).all()
        return round(sum(float(v or 0) for v in rows), 2)

    async def _proven(self):
        found = await self._prove()
        self.assertEqual(found, [], "\n".join(_book_proofs().format_item(i) for i in found))

    async def test_g_sale_dated_between_the_receipt_and_the_settled_sales(self):
        """(g) One more unit sold, entered last but dated day −8½ — after R1, before the
        sale of 3 the first landed cost had settled. In date order:
          count 4 at 10 → pool 4 / 40.00; R1 6 at 15 → 10 / 130.00 (13.00)
          sell 1 (day −8½) at 13.00 = 13.00 → 9 / 117.00
          sell 3 at 13.00 = 39.00 → 6 / 78.00
          LC1 10.00: R1 kept (1 − 1/10) × (1 − 3/9) = 0.9 × 2/3 = 0.6 → 6.00 in stock,
            4.00 cost of sales (was 7.00 / 3.00) → 6 / 84.00 (14.00)
          sell 2 at 14.00 = 28.00 → 4 / 56.00
          R2 5 at 20 → 9 / 156.00 (17.3333); sell 4 × 17.3333 = 69.3332 → 69.33 → 5 / 86.67
          LC2 12.00: R2 kept 1 − 4/9 = 5/9 → 6.6667 → 6.67 in stock, 5.33 cost of sales
            (was 7.20 / 4.80) → 5 / 93.34 (18.668)
          sell 1 at 18.668 = 18.67 → 4 / 74.67
        Cost of sales 13 + 39 + 4.00 + 28 + 69.33 + 5.33 + 18.67 = 177.33; stock 74.67.
        """
        sales, lc1, lc2 = await self._scenario()
        late = await self._sold(1, 8.5)

        self.assertEqual(await self._issued(late), 13.0)
        self.assertEqual([await self._issued(m) for m in sales], [39.0, 28.0, 69.33, 18.67])
        self.assertEqual(await self._capitalized(lc1), 6.0)
        self.assertEqual(await self._capitalized(lc2), 6.67)
        self.assertEqual(await self._sub(), (74.67, 4.0))
        self.assertEqual(await self._gl(self.valuation), 74.67)
        self.assertEqual(await self._gl(self.cogs), 177.33)
        await self._proven()

    async def test_h_receipt_dated_between_the_receipt_and_the_settled_sales(self):
        """(h) A receipt R0 of 5 at 12.00, entered last but dated day −8½. In date order:
          count 4 at 10 → 4 / 40.00; R1 6 at 15 → 10 / 130.00
          R0 5 at 12 → 15 / 190.00 (12.6667)
          sell 3 × 12.6667 = 38.0001 → 38.00 → 12 / 152.00
          LC1 10.00: R1 kept 1 − 3/15 = 0.8 → 8.00 in stock, 2.00 cost of sales → 12 / 160.00
            (13.3333)
          sell 2 × 13.3333 = 26.6666 → 26.67 → 10 / 133.33
          R2 5 at 20 → 15 / 233.33 (15.5553); sell 4 × 15.5553 = 62.2212 → 62.22 → 11 / 171.11
          LC2 12.00: R2 kept 1 − 4/15 = 11/15 → 8.80 in stock, 3.20 cost of sales
            → 11 / 179.91 (16.3555)
          sell 1 × 16.3555 = 16.36 → 10 / 163.55
        Cost of sales 38 + 2.00 + 26.67 + 62.22 + 3.20 + 16.36 = 148.45; stock 163.55.
        """
        sales, lc1, lc2 = await self._scenario()
        await self._received(5, 12.0, 8.5)

        self.assertEqual([await self._issued(m) for m in sales], [38.0, 26.67, 62.22, 16.36])
        self.assertEqual(await self._capitalized(lc1), 8.0)
        self.assertEqual(await self._capitalized(lc2), 8.8)
        self.assertEqual(await self._sub(), (163.55, 10.0))
        self.assertEqual(await self._gl(self.valuation), 163.55)
        self.assertEqual(await self._gl(self.cogs), 148.45)
        await self._proven()


class TestLandedCostDatedAcrossMidnight(PooledBase):
    async def test_a_landed_cost_dated_on_the_local_day_ahead_of_utc(self):
        """Just past local midnight east of UTC the user's day is already tomorrow in UTC
        terms: a landed cost created then carries tomorrow's date (the clock is set here by
        dating it UTC-today + 1). It is folded into the pool NOW, so it is valued now — not at
        tomorrow's midnight, hours after the sale recorded after it and missing from today's
        valuation. Its entry is dated with it, so the books and the layers agree as of today.

        Count in 4 at 10.00, receive 6 at 15.00 (pool 10, 130.00). Landed cost 10.00 on the
        receipt: nothing sold since, all of it kept (140.00, average 14.00). Then 3 sold at
        14.00 = 42.00; 98.00 left for 7."""
        from datetime import timedelta
        from fullfinity.engine.base import utc_now
        await self._variant("Average", cost=10.0)
        await self._count_in(4, 10.0)
        receipt = await self._receive(6, 15.0)
        CostLayer = get_model("CostLayer")
        received_at = max(l.valuation_date for l in await CostLayer.filter(transfer=receipt.id).all())

        LandedCost = get_model("LandedCost")
        today = utc_now().date()
        lc = await LandedCost.create(company=self.company, applies_to="Receipts", currency=self.currency, date=today + timedelta(days=1))
        await lc.update(transfers=[["link", receipt.id]])
        await get_model("LandedCostLine").create(
            landed_cost=lc.id, description="Freight", amount=10.0, split_method="By Value", account=self.freight.id,
        )
        await lc.action_validate()
        sale = await self._sell(3)

        layer = await CostLayer.filter(landed_cost=lc.id).first()
        self.assertLessEqual(layer.valuation_date, utc_now(), "a landed cost is never valued in the future")
        self.assertGreaterEqual(layer.valuation_date, received_at, "nor before the goods it is added to")
        self.assertLessEqual(layer.valuation_date, sale.move_date, "it was in the pool before the sale")
        lc = await LandedCost.filter(id=lc.id).prefetch_related("journal_entry").first()
        self.assertEqual(lc.journal_entry.date, layer.valuation_date.date(), "the entry moves with the layer")
        self.assertEqual(await self._issued(sale), 42.0)
        self.assertEqual(await self._sub(), (98.0, 7.0))

        # Today's valuation (UTC) holds it, and the proofs agree.
        from fullfinity.engine.models import Model
        await Model.flush()
        company = await get_model("Company").filter(id=self.company.id).prefetch_related("currency").first()
        proofs = _book_proofs()
        with as_company(company.id):
            found = await proofs.proof_costing_math(company, today, True)
            found += await proofs.proof_stock_vs_books(company, today, True)
        self.assertEqual(found, [], "\n".join(proofs.format_item(i) for i in found))
        valued = float(await CostLayer.filter(
            company=self.company.id, valuation_date__lte=datetime.combine(today, time.max)).sum("total_cost"))
        self.assertAlmostEqual(valued, 98.0, places=2)


class TestLandedCostFifoBackdated(TestLandedCostPooledBackdated):
    """FIFO keeps its landed cost on the receipt's units — but WHICH of them are still on
    hand when it is applied depends on the history too, so a movement dated back before it
    re-splits it, exactly as recording everything in date order would have."""

    async def _scenario(self):
        return None

    async def test_g_sale_dated_between_the_receipt_and_the_settled_sales(self):
        """Not this class's scenario (the Average one is inherited only for its helpers)."""

    async def test_h_receipt_dated_between_the_receipt_and_the_settled_sales(self):
        """Not this class's scenario (the Average one is inherited only for its helpers)."""

    async def test_i_late_sale_moves_a_receipt_unit_out_before_its_landed_cost(self):
        """FIFO, cost 10. Count 3 at 10.00 (day −5); R 10 at 20.00 (day −2); 1 sold on day
        −2 takes a counted unit: 10.00. A landed cost of 50.00 on R, entered now, finds all
        10 of R on hand: 50.00 capitalised (25.00 a unit).

        Then a sale of 3 dated day −4 is entered. In date order it takes the 3 counted units
        (30.00), so the day −2 sale takes one of R's: 20.00 — R's own cost, since the landed
        cost was entered after it. That unit had gone when the landed cost came: it keeps
        9/10 × 50 = 45.00 and 5.00 is cost of sales. Left: 9 × 25 = 225.00. Cost of sales
        30 + 20 + 5 = 55.00. (Carried over unsplit, the day −2 sale took 25.00 and the
        landed cost kept 50.00 — the unit's landed share became its delivery's instead.)"""
        await self._variant("FIFO", cost=10.0)
        await self._record(3, None, self.stock_loc, "Adjustment", 5, unit_cost=10.0)
        receipt = await self._received(10, 20.0, 2)
        sold = await self._sold(1, 2)
        self.assertEqual(await self._issued(sold), 10.0)
        lc = await self._landed_cost(receipt, 50.0)
        self.assertEqual(await self._capitalized(lc), 50.0)

        late = await self._sold(3, 4)
        self.assertEqual(await self._issued(late), 30.0)
        self.assertEqual(await self._issued(sold), 20.0)
        self.assertEqual(await self._capitalized(lc), 45.0)
        self.assertEqual(await self._sub(), (225.0, 9.0))
        self.assertEqual(await self._gl(self.valuation), 225.0)
        self.assertEqual(await self._gl(self.cogs), 55.0)
        await self._proven()
