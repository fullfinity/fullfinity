# SPDX-License-Identifier: Apache-2.0
"""A new standard cost revalues the stock held at it.

Writing a Standard-costed product's cost used to change only what the NEXT movement was
valued at: the units on hand stayed at the old standard and left at it, so the balance sheet
never showed what the new standard said the stock was worth. Now every write of a standard
(`Product.cost_price`, `ProductVariant.cost`) re-bases the pool at quantity × the new
standard, per company and location, and posts the difference to the stock adjustment
account — the same mechanism and account a costing-method change uses.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_standard_cost_revaluation
"""

import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestStandardCostRevaluation(TestCase):
    async def setUp(self):
        self.sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        self.books = {}
        for key in ("A", "B"):
            self.books[key] = await self._company(key, usd)
        self.categories = {}

    async def _company(self, key, usd):
        """A perpetual-inventory company with its own valuation/adjustment accounts and
        stock in two locations of one warehouse."""
        sfx = self.sfx
        Account = get_model("Account")
        company = (await get_model("Company").create(name=f"SCR {key} {sfx}", currency=usd.id))[0]
        cid = company.id
        valuation = await Account.create(name=f"SCR Stock {key} {sfx}", code=f"S{key}{sfx}", type="Current Assets")
        adjustment = await Account.create(name=f"SCR Reval {key} {sfx}", code=f"R{key}{sfx}", type="Expense")
        for account in (valuation, adjustment):
            await account.update(companies=[["link", cid]])
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("stock_valuation", valuation, cid)
        await Mapping.set_account("stock_adjustment", adjustment, cid)
        seq = await get_model("Sequence").create(name=f"SCR {key} {sfx}", prefix=f"SCR{key}{sfx}-", next_number=1, size=5)
        journal = await get_model("Journal").create(
            name=f"SCR Inventory {key} {sfx}", type="Miscellaneous", company=cid, currency=usd.id,
            numbering_sequence=seq.id,
        )
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("inventory_journal", journal.id, cid)
        await CompanyConfig.set_value("perpetual_inventory", True, cid)
        warehouse = (await get_model("Warehouse").create(name=f"SCR {key} {sfx}", code=f"Q{key}{sfx[:3]}", company=cid))[0]
        await warehouse.fetch_related("location_stock")
        shelf = (await get_model("Location").create(
            name=f"SCR Shelf {key} {sfx}", location_type="Storage", warehouse=warehouse.id,
            parent=warehouse.location_stock.id,
        ))[0]
        return {
            "company": company, "valuation": valuation, "adjustment": adjustment,
            "locations": (warehouse.location_stock, shelf),
        }

    async def _variant(self, method, cost):
        if method not in self.categories:
            category = (await get_model("ProductCategory").create(
                name=f"SCR {method} {self.sfx}", costing_method=method))[0]
            # No per-category override: each company's stock posts to the accounts its own
            # Key Accounts map (set up in `_company`).
            for book in self.books.values():
                with as_company(book["company"].id):
                    category = await get_model("ProductCategory").filter(id=category.id).first()
                    await category.update(stock_valuation_account=None, stock_adjustment_account=None)
            self.categories[method] = category
        product = (await get_model("Product").create(
            name=f"SCR {method} item {self.sfx}", track_inventory=True, tracking="None",
            category=self.categories[method].id,
        ))[0]
        # Shared master data; each company sets its own standard.
        for key in self.books:
            with as_company(self.books[key]["company"].id):
                product = await get_model("Product").filter(id=product.id).first()
                await product.update(cost_price=cost)
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _stock(self, variant, key, quantities):
        book = self.books[key]
        with as_company(book["company"].id):
            for location, qty in zip(book["locations"], quantities):
                await get_model("TransferMove").record(
                    product_variant=variant, quantity=qty, dest_location=location,
                    move_type="Adjustment", origin="SCR opening",
                )

    async def _set_standard(self, variant, key, cost):
        with as_company(self.books[key]["company"].id):
            product = await get_model("Product").filter(id=variant.product_id).first()
            await product.update(cost_price=cost)

    async def _gl(self, account):
        """Posted balance of ``account``, read as the company that owns it."""
        owner = next(book["company"].id for book in self.books.values()
                     if account.id in (book["valuation"].id, book["adjustment"].id))
        with as_company(owner):
            lines = await get_model("JournalEntryLine").filter(account=account.id).prefetch_related("entry").all()
        return round(sum(l.debit - l.credit for l in lines if l.entry and l.entry.state == "Posted"), 2)

    async def _layers(self, variant, key, location=None):
        """(Σ total_cost, Σ open quantity, Σ open value) of one company's layers."""
        cid = self.books[key]["company"].id
        filters = {"company": cid, "product_variant": variant.id}
        if location is not None:
            filters["location"] = location.id
        with as_company(cid):
            rows = await get_model("CostLayer").filter(**filters).values_list(
                "total_cost", "remaining_qty", "remaining_value").all()
        return (round(sum(float(r[0] or 0) for r in rows), 2),
                round(sum(float(r[1] or 0) for r in rows), 3),
                round(sum(float(r[2] or 0) for r in rows), 2))

    async def _standard(self, variant, key):
        with as_company(self.books[key]["company"].id):
            fresh = await get_model("ProductVariant").filter(id=variant.id).first()
            return float(await fresh.get_cost_price())

    async def _assert_carried_at_standard(self, variant, key):
        """Every location's open stock is quantity × the standard in force, and the stock
        valuation account is the layers."""
        standard = await self._standard(variant, key)
        book = self.books[key]
        for location in book["locations"]:
            _total, qty, held = await self._layers(variant, key, location)
            self.assertAlmostEqual(held, round(qty * standard, 2), places=2, msg=f"{key} {location.name}: {held} for {qty} at {standard}")
        total, _qty, _held = await self._layers(variant, key)
        gl = await self._gl(book["valuation"])
        self.assertAlmostEqual(gl, total, places=2, msg=f"{key} GL {gl} vs layers {total}")

    async def test_raise_and_lower_with_stock_in_two_locations_and_two_companies(self):
        variant = await self._variant("Standard", 10.0)
        await self._stock(variant, "A", (6, 4))
        await self._stock(variant, "B", (3, 2))
        for key in ("A", "B"):
            await self._assert_carried_at_standard(variant, key)
        a, b = self.books["A"], self.books["B"]
        self.assertEqual(await self._gl(a["valuation"]), 100.0)
        self.assertEqual(await self._gl(b["valuation"]), 50.0)

        # The count that brought the stock in credited the adjustment account; the
        # revaluations are measured from there.
        self.assertEqual(await self._gl(a["adjustment"]), -100.0)

        # Raise A's standard: 10 units on hand gain 2 each.
        await self._set_standard(variant, "A", 12.0)
        self.assertEqual(await self._gl(a["valuation"]), 120.0)
        self.assertEqual(await self._gl(a["adjustment"]), -120.0)
        for key in ("A", "B"):
            await self._assert_carried_at_standard(variant, key)
        # A's standard is A's: B's standard, stock and books are exactly as they were.
        self.assertEqual(await self._standard(variant, "B"), 10.0)
        self.assertEqual(await self._gl(b["valuation"]), 50.0)
        self.assertEqual(await self._gl(b["adjustment"]), -50.0)
        self.assertEqual(await self._layers(variant, "B"), (50.0, 5.0, 50.0))

        # Lower it: 10 units lose 3.5 each.
        await self._set_standard(variant, "A", 8.5)
        self.assertEqual(await self._gl(a["valuation"]), 85.0)
        self.assertEqual(await self._gl(a["adjustment"]), -85.0)
        for key in ("A", "B"):
            await self._assert_carried_at_standard(variant, key)

        # B lowers its own: only B moves.
        await self._set_standard(variant, "B", 9.0)
        self.assertEqual(await self._gl(b["valuation"]), 45.0)
        self.assertEqual(await self._gl(b["adjustment"]), -45.0)
        self.assertEqual(await self._standard(variant, "A"), 8.5)
        self.assertEqual(await self._gl(a["valuation"]), 85.0)

        # Writing the same standard again changes nothing: no further entry, no new layer.
        with as_company(a["company"].id):
            layer_count = await get_model("CostLayer").filter(product_variant=variant.id).count()
        await self._set_standard(variant, "A", 8.5)
        self.assertEqual(await self._gl(a["adjustment"]), -85.0)
        with as_company(a["company"].id):
            self.assertEqual(
                await get_model("CostLayer").filter(product_variant=variant.id).count(), layer_count
            )

        # The revaluation is on record: the re-basing layers name the change, per location.
        with as_company(a["company"].id):
            origins = await get_model("CostLayer").filter(
                product_variant=variant.id, company=a["company"].id, origin__icontains="Standard cost",
            ).values_list("location__id", flat=True).all()
        self.assertEqual(set(origins), {loc.id for loc in a["locations"]})

        # Stock leaves at the new standard.
        with as_company(a["company"].id):
            customer = (await get_model("Location").create(name=f"SCR Cust {self.sfx}", location_type="Customer"))[0]
            await get_model("TransferMove").record(
                product_variant=variant, quantity=6, source_location=a["locations"][0],
                dest_location=customer, move_type="Delivery", origin="SCR sale",
            )
        await self._assert_carried_at_standard(variant, "A")
        self.assertEqual(await self._gl(a["valuation"]), 34.0)

    async def test_variant_cost_write_revalues(self):
        variant = await self._variant("Standard", 10.0)
        await self._stock(variant, "A", (5, 5))
        with as_company(self.books["A"]["company"].id):
            await variant.update(cost=11.0)
        self.assertEqual(await self._standard(variant, "A"), 11.0)
        self.assertEqual(await self._gl(self.books["A"]["valuation"]), 110.0)
        self.assertEqual(await self._gl(self.books["A"]["adjustment"]), -110.0)  # count + revaluation
        await self._assert_carried_at_standard(variant, "A")

    async def test_no_stock_posts_nothing(self):
        variant = await self._variant("Standard", 10.0)
        await self._set_standard(variant, "A", 14.0)
        a = self.books["A"]
        self.assertEqual(await self._gl(a["valuation"]), 0.0)
        self.assertEqual(await self._gl(a["adjustment"]), 0.0)
        with as_company(a["company"].id):
            self.assertFalse(await get_model("CostLayer").filter(product_variant=variant.id).exists())

    async def test_fifo_cost_change_revalues_nothing(self):
        variant = await self._variant("FIFO", 10.0)
        await self._stock(variant, "A", (5, 5))
        before = await self._layers(variant, "A")
        adjustment = await self._gl(self.books["A"]["adjustment"])
        await self._set_standard(variant, "A", 25.0)
        self.assertEqual(await self._layers(variant, "A"), before)
        self.assertEqual(await self._gl(self.books["A"]["adjustment"]), adjustment)
        await self._assert_carried_at_standard_fifo(variant)

    async def _assert_carried_at_standard_fifo(self, variant):
        total, _qty, _held = await self._layers(variant, "A")
        self.assertAlmostEqual(await self._gl(self.books["A"]["valuation"]), total, places=2)

    async def _switch(self, variant, key, method):
        """Change the variant's category to ``method`` through the costing wizard."""
        with as_company(self.books[key]["company"].id):
            category = await get_model("ProductCategory").filter(id=self.categories["Standard"].id).first()
            wizard = await get_model("CostingMethodWizard").new({}, True, ctx={"active_id": category.id})
            wizard.new_method = method
            await wizard.on_new_method_change()
            revaluation = float(wizard.revaluation)
            await wizard.action_confirm()
        return revaluation

    async def test_costing_method_change_after_an_issue_before_any_layer(self):
        """Stock issued before any layer existed: the switch neither books that issue's
        value back into stock nor re-prices the units on hand, and the stock account stays
        the layers through every step."""
        variant = await self._variant("Standard", 10.0)
        a = self.books["A"]
        front, back = a["locations"]
        with as_company(a["company"].id):
            customer = (await get_model("Location").create(name=f"SCR Cust {self.sfx}", location_type="Customer"))[0]
            # Stock from before any layer existed (an opening balance with no cost history).
            await get_model("StockLevel").create(product_variant=variant, location=front, quantity=4)
            await get_model("TransferMove").record(
                product_variant=variant, quantity=4, source_location=front,
                dest_location=customer, move_type="Delivery", origin="SCR early sale",
            )
            await get_model("TransferMove").record(
                product_variant=variant, quantity=6, dest_location=back,
                move_type="Adjustment", origin="SCR count",
            )
        self.assertEqual(await self._gl(a["valuation"]), 20.0)
        self.assertEqual(await self._layers(variant, "A"), (20.0, 6.0, 60.0))
        adjustment = await self._gl(a["adjustment"])

        for method in ("FIFO", "Standard", "Average"):
            self.assertEqual(await self._switch(variant, "A", method), 0.0, method)
            self.assertEqual(await self._gl(a["adjustment"]), adjustment, method)
            self.assertEqual(await self._gl(a["valuation"]), 20.0, method)
            self.assertEqual(await self._layers(variant, "A"), (20.0, 6.0, 60.0), method)
            self.assertEqual(await self._layers(variant, "A", back), (60.0, 6.0, 60.0), method)

        # Back on Standard, a real change of standard is a real revaluation of the six units.
        self.assertEqual(await self._switch(variant, "A", "Standard"), 0.0)
        await self._set_standard(variant, "A", 12.0)
        self.assertEqual(await self._gl(a["valuation"]), 32.0)
        self.assertEqual(await self._layers(variant, "A"), (32.0, 6.0, 72.0))
