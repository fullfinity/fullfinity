# SPDX-License-Identifier: Apache-2.0
"""Under Average costing the open layers still carry the book value after an issue.

An Average issue takes the average cost off the books, while the receipts it draws on used to
release their OWN cost from `remaining_value`. Every issue moved the open layers' remaining
value a little further from Σ total_cost — which is what a negative-stock true-up, a relabel
and a rental conversion read as "the value of the stock on hand". Found by the
simulated-company book proofs (tests/book_proofs.py, `stock_vs_books`): after a month of
trading a lamp's open layers held 627.06 against a book value of 617.94.

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_average_remaining_value
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestAverageRemainingValue(TestCase):
    async def test_issue_keeps_open_layers_at_book_value(self):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Avg Pool {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(name=f"AP {sfx}", code=f"A{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        stock = warehouse.location_stock
        Location = get_model("Location")
        supplier = await Location.filter(location_type="Supplier").first()
        customer = await Location.filter(location_type="Customer").first()
        category = (await get_model("ProductCategory").create(name=f"AP Avg {sfx}", costing_method="Average"))[0]
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        with as_company(company.id):
            product = (await get_model("Product").create(
                name=f"AP Lamp {sfx}", default_code=f"AP-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=10.0, company=company.id,
            ))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            await Move.record(product_variant=variant, quantity=10, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=10.0, origin="test")
            await Move.record(product_variant=variant, quantity=10, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=13.0, origin="test")
            for qty in (5, 3, 4):
                await Move.record(product_variant=variant, quantity=qty, source_location=stock,
                                  dest_location=customer, move_type="Delivery", origin="test")

                layers = CostLayer.filter(product_variant=variant.id, company=company.id)
                book = float(await layers.sum("total_cost"))
                held = float(await layers.sum("remaining_value"))
                self.assertAlmostEqual(held, book, places=2,
                                       msg=f"after issuing {qty}: open layers {held} vs book {book}")
            # 8 units left, carried at the average: the pool still agrees with itself.
            pool_qty, book_value = await CostLayer.pool_state(variant, company=company)
            self.assertAlmostEqual(pool_qty, 8.0, places=3)
            self.assertAlmostEqual(book_value, held, places=2)


class TestAverageRelocation(TestCase):
    async def test_a_relocation_leaves_nothing_behind(self):
        """A pick to packing, then packing to output: under Average the move used to be
        priced at the policy average while the layers it emptied released their own value,
        so the packing location kept the difference with no stock to carry it."""
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Avg Reloc {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(name=f"AR {sfx}", code=f"R{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        Location = get_model("Location")
        stock = warehouse.location_stock
        packing = (await Location.create(name=f"AR Pack {sfx}", location_type="Storage", warehouse=warehouse.id))[0]
        output = (await Location.create(name=f"AR Out {sfx}", location_type="Storage", warehouse=warehouse.id))[0]
        supplier = await Location.filter(location_type="Supplier").first()
        customer = await Location.filter(location_type="Customer").first()
        category = (await get_model("ProductCategory").create(name=f"AR Avg {sfx}", costing_method="Average"))[0]
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        with as_company(company.id):
            product = (await get_model("Product").create(
                name=f"AR Lamp {sfx}", default_code=f"AR-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=10.0, company=company.id,
            ))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            await Move.record(product_variant=variant, quantity=3, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=10.0, origin="test")
            await Move.record(product_variant=variant, quantity=7, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=13.37, origin="test")
            await Move.record(product_variant=variant, quantity=2, source_location=stock,
                              dest_location=customer, move_type="Delivery", origin="test")
            await Move.record(product_variant=variant, quantity=3, source_location=stock,
                              dest_location=packing, move_type="Internal", origin="test")
            # The average moves while the goods sit at packing.
            await Move.record(product_variant=variant, quantity=5, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=21.0, origin="test")
            await Move.record(product_variant=variant, quantity=3, source_location=packing,
                              dest_location=output, move_type="Internal", origin="test")

            for location in (stock, packing, output):
                layers = CostLayer.filter(product_variant=variant.id, company=company.id, location=location.id)
                book = float(await layers.sum("total_cost"))
                held = float(await layers.sum("remaining_value"))
                self.assertAlmostEqual(held, book, places=2, msg=f"{location.name}: open {held} vs book {book}")
            packing_book = float(await CostLayer.filter(
                product_variant=variant.id, company=company.id, location=packing.id).sum("total_cost"))
            self.assertAlmostEqual(packing_book, 0.0, places=2)


    async def test_the_last_units_out_of_a_location_leave_nothing_behind(self):
        """Goods picked to packing at one average and shipped from there after the average
        moved: once packing is empty its book must be too — the difference goes back to the
        pool, where the stock is."""
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Avg Ship {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(name=f"AS {sfx}", code=f"S{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        Location = get_model("Location")
        stock = warehouse.location_stock
        packing = (await Location.create(name=f"AS Pack {sfx}", location_type="Storage", warehouse=warehouse.id))[0]
        supplier = await Location.filter(location_type="Supplier").first()
        customer = await Location.filter(location_type="Customer").first()
        category = (await get_model("ProductCategory").create(name=f"AS Avg {sfx}", costing_method="Average"))[0]
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        with as_company(company.id):
            product = (await get_model("Product").create(
                name=f"AS Lamp {sfx}", default_code=f"AS-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=10.0, company=company.id,
            ))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            await Move.record(product_variant=variant, quantity=6, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=10.0, origin="test")
            await Move.record(product_variant=variant, quantity=2, source_location=stock,
                              dest_location=packing, move_type="Internal", origin="test")
            await Move.record(product_variant=variant, quantity=4, source_location=supplier,
                              dest_location=stock, move_type="Receipt", unit_cost=17.33, origin="test")
            await Move.record(product_variant=variant, quantity=2, source_location=packing,
                              dest_location=customer, move_type="Delivery", origin="test")
            for location in (stock, packing):
                layers = CostLayer.filter(product_variant=variant.id, company=company.id, location=location.id)
                book = float(await layers.sum("total_cost"))
                held = float(await layers.sum("remaining_value"))
                self.assertAlmostEqual(held, book, places=2, msg=f"{location.name}: open {held} vs book {book}")



class TestStandardCarriesWhatItHolds(TestCase):
    async def test_extra_value_leaves_with_relocated_standard_goods(self):
        """Standard goods carrying a landed cost, put away to another bin and shipped from
        there: the issue must take everything those units carry, or the extra stays behind
        in a bin with nothing in it."""
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Std Carry {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(name=f"SC {sfx}", code=f"C{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        Location = get_model("Location")
        stock = warehouse.location_stock
        shelf = (await Location.create(name=f"SC Shelf {sfx}", location_type="Storage", warehouse=warehouse.id))[0]
        supplier = await Location.filter(location_type="Supplier").first()
        customer = await Location.filter(location_type="Customer").first()
        category = (await get_model("ProductCategory").create(name=f"SC Std {sfx}", costing_method="Standard"))[0]
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        with as_company(company.id):
            product = (await get_model("Product").create(
                name=f"SC Mat {sfx}", default_code=f"SC-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=22.0, company=company.id,
            ))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            receipt = await Move.record(product_variant=variant, quantity=4, source_location=supplier,
                                        dest_location=stock, move_type="Receipt", origin="test")
            received = await CostLayer.filter(transfer_move=receipt.id, quantity__gt=0).all()
            await CostLayer.apply_value_adjustment(variant, company, 2.84, received)  # a landed cost
            await Move.record(product_variant=variant, quantity=4, source_location=stock,
                              dest_location=shelf, move_type="Internal", origin="test")
            await Move.record(product_variant=variant, quantity=4, source_location=shelf,
                              dest_location=customer, move_type="Delivery", origin="test")
            for location in (stock, shelf):
                book = float(await CostLayer.filter(
                    product_variant=variant.id, company=company.id, location=location.id).sum("total_cost"))
                self.assertAlmostEqual(book, 0.0, places=2, msg=f"{location.name} kept {book}")


class _TwoLocations(TestCase):
    """A company with a stock location and a packing location, and one product."""

    async def _world(self, method, tag):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        self.company = (await get_model("Company").create(name=f"{tag} {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(self.company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(
                name=f"{tag} {sfx}", code=f"{tag[:1]}{sfx[:4]}", company=self.company.id))[0]
        await warehouse.fetch_related("location_stock")
        Location = get_model("Location")
        self.stock = warehouse.location_stock
        self.packing = (await Location.create(name=f"{tag} Pack {sfx}", location_type="Storage", warehouse=warehouse.id))[0]
        self.supplier = await Location.filter(location_type="Supplier").first()
        self.customer = await Location.filter(location_type="Customer").first()
        category = (await get_model("ProductCategory").create(name=f"{tag} {method} {sfx}", costing_method=method))[0]
        with as_company(self.company.id):
            product = (await get_model("Product").create(
                name=f"{tag} item {sfx}", default_code=f"{tag[:2]}-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=10.0, company=self.company.id,
            ))[0]
            self.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _move(self, qty, source, dest, move_type, unit_cost=None):
        vals = {"unit_cost": unit_cost} if unit_cost is not None else {}
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=source,
            dest_location=dest, move_type=move_type, origin="test", **vals)

    async def _at(self, location):
        """(book value, remaining value of the open layers) at ``location``."""
        layers = get_model("CostLayer").filter(
            product_variant=self.variant.id, company=self.company.id, location=location.id)
        return (round(float(await layers.sum("total_cost")), 2),
                round(float(await layers.sum("remaining_value")), 2))


class TestAverageRelocationCarriesTheAverage(_TwoLocations):
    async def test_a_pick_to_packing_moves_the_company_average(self):
        """3 @ 10.00 + 4 @ 11.00 = 74.00 for 7, an average of 10.5714. A pick of 3 to
        packing carries 3 × 10.5714 = 31.71 — not the 30.00 the oldest receipt held — and
        stock keeps 74.00 − 31.71 = 42.29. The delivery out of packing then takes the
        average (31.71) and finds exactly that there: no value has to be moved between
        locations to make the books agree."""
        await self._world("Average", "AvgPick")
        CostLayer = get_model("CostLayer")
        with as_company(self.company.id):
            await self._move(3, self.supplier, self.stock, "Receipt", unit_cost=10.0)
            await self._move(4, self.supplier, self.stock, "Receipt", unit_cost=11.0)
            pick = await self._move(3, self.stock, self.packing, "Internal")
            self.assertEqual(await self._at(self.packing), (31.71, 31.71))
            self.assertEqual(await self._at(self.stock), (42.29, 42.29))
            # Value-neutral for the company: what left stock is what reached packing.
            moved = [round(float(v), 2) for v in await CostLayer.filter(transfer_move=pick.id)
                     .order_by("id").values_list("total_cost", flat=True).all()]
            self.assertEqual(sorted(moved), [-31.71, 31.71])

            ship = await self._move(3, self.packing, self.customer, "Delivery")
            rows = await CostLayer.filter(transfer_move=ship.id).values_list(
                "location", "quantity", "total_cost").all()
            self.assertEqual([(r[0], float(r[1]), round(float(r[2]), 2)) for r in rows],
                             [(self.packing.id, -3.0, -31.71)],
                             "the delivery is one row at the average, with no value carried between locations")
            self.assertEqual(await self._at(self.packing), (0.0, 0.0))
            self.assertEqual(await self._at(self.stock), (42.29, 42.29))


class TestValueAdjustmentStaysWhereItIsBooked(_TwoLocations):
    """4 received @ 10.00 into stock, 2 of them picked to packing, then +4.00 on the receipt
    (a landed cost, a bill's price difference). No issue since: all of it is capitalised.
    Each location's open layers must still hold exactly what is booked there."""

    async def _adjust(self):
        CostLayer = get_model("CostLayer")
        receipt = await self._move(4, self.supplier, self.stock, "Receipt", unit_cost=10.0)
        await self._move(2, self.stock, self.packing, "Internal")
        received = await CostLayer.filter(transfer_move=receipt.id, quantity__gt=0).all()
        capitalized, expensed = await CostLayer.apply_value_adjustment(
            self.variant, self.company, 4.0, received)
        self.assertEqual((capitalized, expensed), (4.0, 0.0))

    async def test_average_puts_the_whole_share_at_one_location(self):
        """Average: the pool is one, so the 4.00 goes to ONE location — stock, which holds the
        receipt (tied on quantity with packing) — value layer and folds together:
        stock 20.00 + 4.00 = 24.00, packing untouched at 20.00."""
        await self._world("Average", "AvgAdj")
        with as_company(self.company.id):
            await self._adjust()
            self.assertEqual(await self._at(self.stock), (24.0, 24.0))
            self.assertEqual(await self._at(self.packing), (20.0, 20.0))

    async def test_fifo_books_each_location_its_own_share(self):
        """FIFO: the units are the receipt's, 2 at stock and 2 at packing, so each location
        gets 2.00 — and its own value-only layer for it: 22.00 and 22.00."""
        await self._world("FIFO", "FifoAdj")
        with as_company(self.company.id):
            await self._adjust()
            self.assertEqual(await self._at(self.stock), (22.0, 22.0))
            self.assertEqual(await self._at(self.packing), (22.0, 22.0))


class TestPutAwayIntoStockBelowZero(_TwoLocations):
    async def test_a_put_away_into_a_deficit_carries_what_the_input_zone_held(self):
        """Two-step reception, Average, cost 10, stock allowed below zero. Every cycle ships 8
        from stock and buys 8 at 12.22 = 97.76 into the input zone, then puts them away.

        Cycle 1. Nothing on hand: the 5 shipped first are a deficit, valued at the cost 10.00
        (50.00). 8 in at 12.22 = 97.76 at the input zone. The put-away empties the input zone,
        so the 8 carry what it held — 97.76, not the company "average" (47.76 / 3 = 15.92,
        an average over a pool below zero). 5 of them fill the hole: their share is
        5/8 × 97.76 = 61.10 against the 50.00 issued, a true-up of 11.10. Left: 3 units at
        97.76 − 61.10 = 36.66 (12.22 each); the input zone holds nothing and is worth
        nothing.

        Cycle 2. 8 shipped: 3 at the average 12.22 = 36.66 and 5 more below zero at that
        average, 61.10 — 97.76. 8 in at 12.22 and put away: the 5 fill the hole at exactly
        what they were issued at (no true-up), 3 left at 36.66. The same figures every cycle;
        carried at a polluted average the input zone kept the difference with nothing to
        hold it and the issue value grew about fourfold a month."""
        await self._world("Average", "AvgDeficit")
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        input_zone = self.packing
        issued = []
        with as_company(self.company.id):
            for cycle in range(2):
                ship = await Move.record(
                    product_variant=self.variant, quantity=8 if cycle else 5, source_location=self.stock,
                    dest_location=self.customer, move_type="Delivery", origin="ship", allow_negative=True)
                issued.append(round(-float(await CostLayer.filter(transfer_move=ship.id).sum("total_cost")), 2))
                await self._move(8, self.supplier, input_zone, "Receipt", unit_cost=12.22)
                await self._move(8, input_zone, self.stock, "Internal")
                self.assertEqual(await self._at(input_zone), (0.0, 0.0), f"cycle {cycle + 1}: input zone")
                self.assertEqual(await self._at(self.stock), (36.66, 36.66), f"cycle {cycle + 1}: stock")
            self.assertEqual(issued, [50.0, 97.76])
            layers = CostLayer.filter(product_variant=self.variant.id, company=self.company.id)
            self.assertEqual(round(float(await layers.sum("total_cost")), 2), 36.66)
            self.assertEqual(round(float(await layers.sum("remaining_qty")), 4), 3.0)


class TestBackDateAcrossASettledRun(_TwoLocations):
    async def test_a_late_delivery_of_a_manufactured_product(self):
        """Average. 2 kits in at 30.00 (day −10): 60.00. A run on day −5 consumes 4
        components (4 × 5.00 = 20.00) and makes 2 kits, worth what went in: 20.00. The run is
        settled. Today 1 kit ships at (60 + 20) / 4 = 20.00.

        Then the warehouse enters a delivery of 1 kit that left on day −7, before the run —
        refused until now ("revalued … a production run settled"), though a settlement only
        receives at production what the run made. On day −7 the pool was 2 kits at 30.00:
        it ships at 30.00. The run's 2 kits still come in at 20.00, and today's delivery is
        re-costed at (60 − 30 + 20) / 3 = 16.6667 → 16.67. Left: 50 − 16.67 = 33.33 for 2
        kits; nothing at production."""
        from datetime import timedelta
        from fullfinity.engine.base import utc_now
        await self._world("Average", "AvgRun")
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        kit = self.variant
        production = (await get_model("Location").create(
            name="AvgRun Production", location_type="Production", warehouse=self.stock.warehouse_id))[0]
        now = utc_now()
        with as_company(self.company.id):
            category = (await get_model("ProductCategory").create(name="AvgRun comps", costing_method="Average"))[0]
            comp_product = (await get_model("Product").create(
                name="AvgRun comp", track_inventory=True, tracking="None", category=category.id,
                cost_price=5.0, company=self.company.id))[0]
            comp = await get_model("ProductVariant").filter(product=comp_product.id).first()

            await Move.record(product_variant=kit, quantity=2, source_location=self.supplier, dest_location=self.stock,
                              move_type="Receipt", unit_cost=30.0, origin="opening", move_date=now - timedelta(days=10))
            await Move.record(product_variant=comp, quantity=4, source_location=self.supplier, dest_location=self.stock,
                              move_type="Receipt", unit_cost=5.0, origin="comps", move_date=now - timedelta(days=6))
            consume = await Move.record(product_variant=comp, quantity=4, source_location=self.stock,
                                        dest_location=production, move_type="Internal", origin="RUN-1",
                                        move_date=now - timedelta(days=5))
            before_output = await CostLayer.filter().include_archived().order_by("id DESC").first()
            await Move.record(product_variant=kit, quantity=2, source_location=production, dest_location=self.stock,
                              move_type="Internal", unit_cost=10.0, origin="RUN-1", move_date=now - timedelta(days=5))
            consumed = await CostLayer.filter(transfer_move=consume.id, location=production.id, quantity__gt=0).all()
            await CostLayer.settle_production_run(production, consumed, before_output.id, kit, reference="RUN-1")

            today = await Move.record(product_variant=kit, quantity=1, source_location=self.stock,
                                      dest_location=self.customer, move_type="Delivery", origin="today")
            self.assertEqual(round(-float(await CostLayer.filter(transfer_move=today.id).sum("total_cost")), 2), 20.0)

            late = await Move.record(product_variant=kit, quantity=1, source_location=self.stock,
                                     dest_location=self.customer, move_type="Delivery", origin="late",
                                     move_date=now - timedelta(days=7))
            self.assertEqual(round(-float(await CostLayer.filter(transfer_move=late.id).sum("total_cost")), 2), 30.0)
            self.assertEqual(round(-float(await CostLayer.filter(transfer_move=today.id).sum("total_cost")), 2), 16.67)
            kits = CostLayer.filter(product_variant=kit.id, company=self.company.id)
            self.assertEqual(round(float(await kits.sum("total_cost")), 2), 33.33)
            self.assertEqual(round(float(await kits.sum("quantity")), 4), 2.0)
            at_production = CostLayer.filter(product_variant=kit.id, location=production.id)
            self.assertEqual(round(float(await at_production.sum("total_cost")), 2), 0.0)
            self.assertEqual(round(float(await at_production.sum("quantity")), 4), 0.0)
            self.assertEqual(await self._at(self.stock), (33.33, 33.33))

    async def test_a_late_issue_of_a_component_is_still_refused(self):
        """The settlement drew the components off production outside any move; re-costing
        the move that brought them there would reopen them. Still refused, with the reason."""
        from datetime import timedelta
        from fullfinity.engine.base import utc_now, UserError
        await self._world("Average", "AvgComp")
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        comp = self.variant
        production = (await get_model("Location").create(
            name="AvgComp Production", location_type="Production", warehouse=self.stock.warehouse_id))[0]
        now = utc_now()
        with as_company(self.company.id):
            await Move.record(product_variant=comp, quantity=6, source_location=self.supplier, dest_location=self.stock,
                              move_type="Receipt", unit_cost=5.0, origin="comps", move_date=now - timedelta(days=6))
            consume = await Move.record(product_variant=comp, quantity=4, source_location=self.stock,
                                        dest_location=production, move_type="Internal", origin="RUN-2",
                                        move_date=now - timedelta(days=5))
            before_output = await CostLayer.filter().include_archived().order_by("id DESC").first()
            consumed = await CostLayer.filter(transfer_move=consume.id, location=production.id, quantity__gt=0).all()
            await CostLayer.settle_production_run(production, consumed, before_output.id, None, reference="RUN-2")
            with self.assertRaises(UserError):
                await Move.record(product_variant=comp, quantity=1, source_location=self.stock,
                                  dest_location=self.customer, move_type="Delivery", origin="late",
                                  move_date=now - timedelta(days=5, hours=1))


class TestSerialAdjustmentFollowsItsOwnUnits(_TwoLocations):
    async def test_a_bill_difference_stays_on_the_receipts_own_serials(self):
        """FIFO, serial-tracked. Receipt A brings S1 and S2 at 100.00; receipt B, later,
        brings S3 at 100.00. S1 is sold. Then A's bill comes in 2.00 dearer.

        A's own units still on hand: S2 alone, 1 of the 2 it received — 1.00 is kept, on
        S2 (101.00), and 1.00 is cost of sales. S3 is B's and stays at 100.00. (Taking "the
        newest stock" for A's units folded the whole 2.00 in, 1.00 of it onto S3.)"""
        await self._world("FIFO", "SerialAdj")
        CostLayer = get_model("CostLayer")
        Lot = get_model("Lot")
        Move = get_model("TransferMove")
        with as_company(self.company.id):
            product = await get_model("Product").filter(id=self.variant.product_id).first()
            await product.update(tracking="Serial")
            lots = {}
            for name in ("S1", "S2", "S3"):
                lots[name] = (await Lot.create(name=f"{name}-{self.variant.id}", product=product.id, lot_type="Serial"))[0]
            received = []
            for name in ("S1", "S2"):
                move = await Move.record(product_variant=self.variant, quantity=1, source_location=self.supplier,
                                         dest_location=self.stock, move_type="Receipt", unit_cost=100.0,
                                         lot=lots[name], origin="A")
                received += await CostLayer.filter(transfer_move=move.id, quantity__gt=0).all()
            await Move.record(product_variant=self.variant, quantity=1, source_location=self.supplier,
                              dest_location=self.stock, move_type="Receipt", unit_cost=100.0,
                              lot=lots["S3"], origin="B")
            await Move.record(product_variant=self.variant, quantity=1, source_location=self.stock,
                              dest_location=self.customer, move_type="Delivery", lot=lots["S1"], origin="sale")

            capitalized, expensed = await CostLayer.apply_value_adjustment(
                self.variant, self.company, 2.0, received)
            self.assertEqual((capitalized, expensed), (1.0, 1.0))
            held = {}
            for name in ("S2", "S3"):
                held[name] = round(float(await CostLayer.filter(
                    product_variant=self.variant.id, lot=lots[name].id, remaining_qty__gt=0,
                ).sum("remaining_value")), 2)
            self.assertEqual(held, {"S2": 101.0, "S3": 100.0})
            self.assertEqual(await self._at(self.stock), (201.0, 201.0))
